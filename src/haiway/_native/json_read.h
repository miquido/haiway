/* ------------------------------------------------------------ json decoding */

/*
 * An instance read from JSON without the intermediate Python containers, validated as
 * it is read. The decoder is not the authority on what is wrong with a document: a
 * syntax error, a key which is not an attribute, a value which does not validate - any
 * of them makes it decline, and the standard library reads the document again and
 * raises the error with its position. A document which is right is read once.
 *
 * What runs code of the user - a validator, a verifier, a class validating itself, a
 * default which is computed, a constructor of the class's own - is kept pending, as the
 * document spells it, and run once the whole document is known to be right, in the order
 * of the attributes, so a document refused for something else never runs it. Whether a
 * value given for an attribute runs any is told by `field_pure`, with everything it nests,
 * in one place - and whether a default which is not given does, by that and by the default
 * being the same every time. A class holding such code nested in a tuple is as pending as
 * one in a sequence. The one thing which is not left to the standard library is a failure of that code, or of what
 * is validated with it: it has run, and reading the document again would run it again, so
 * the failure is reported where it is, the way validating the instance reports it.
 */

typedef enum {
    PENDING_VALIDATE,  /* a value read, to validate */
    PENDING_COMPUTE,   /* a default which is computed */
    PENDING_FINISH     /* an instance to let go of, once all of it is bound */
} PendingKind;

typedef struct {
    PendingKind kind;
    PyObject *owner;     /* the instance the value belongs to */
    union {
        struct {
            Py_ssize_t index;  /* the attribute of the owner */
            Spec *spec;
            PyObject *value;  /* what was read, owned */
        } validate;
        struct {
            Py_ssize_t index;  /* the attribute of the owner */
        } compute;
        /* PENDING_FINISH carries nothing but its owner */
    };
} Pending;

typedef struct {
    ModuleState *state;
    const char *p;
    const char *end;
    Pending *pending;
    Py_ssize_t pending_count;
    Py_ssize_t pending_capacity;
    int depth;
    int limit;  /* how deep a document goes, which is as far as Python recurses */
    int repeated;  /* a key of an object was repeated - json.loads keeps the last, so a union it is within reads the document */
    int ignore_extra;  /* a key which is not an attribute is skipped, rather than declining the document */
} Decoder;

static Pending *
next_pending(Decoder *d, PendingKind kind, PyObject *owner)
{
    if (d->pending_count == d->pending_capacity) {
        Py_ssize_t capacity = d->pending_capacity == 0 ? 8 : d->pending_capacity * 2;
        Pending *grown = PyMem_Realloc(d->pending, (size_t)capacity * sizeof(Pending));
        if (grown == NULL) {
            PyErr_NoMemory();
            return NULL;
        }
        d->pending = grown;
        d->pending_capacity = capacity;
    }
    Pending *item = &d->pending[d->pending_count++];
    item->kind = kind;
    item->owner = owner;
    return item;
}

static int
add_pending_validate(Decoder *d, PyObject *owner, Py_ssize_t index, Spec *spec, PyObject *value)
{
    Pending *item = next_pending(d, PENDING_VALIDATE, owner);
    if (item == NULL) return 0;
    item->validate.index = index;
    item->validate.spec = spec;
    item->validate.value = value;
    return 1;
}

static int
add_pending_compute(Decoder *d, PyObject *owner, Py_ssize_t index)
{
    Pending *item = next_pending(d, PENDING_COMPUTE, owner);
    if (item == NULL) return 0;
    item->compute.index = index;
    return 1;
}

static int
add_pending_finish(Decoder *d, PyObject *owner)
{
    return next_pending(d, PENDING_FINISH, owner) != NULL;
}

/* the attribute a value is kept pending for - of what has one, which a finish has not */
static inline Py_ssize_t
pending_index(const Pending *item)
{
    switch (item->kind) {
        case PENDING_VALIDATE:
            return item->validate.index;
        case PENDING_COMPUTE:
            return item->compute.index;
        case PENDING_FINISH:
            break;
    }
    Py_UNREACHABLE();
}

/*
 * What was kept for an instance, in the order of its attributes - which is the order they
 * are validated in when the document is not read here, so the code of the user runs in the
 * same order, and the first which fails is the same one. Only an instance holding code of
 * the user keeps anything pending, so what lies after `mark` is its own, but for the
 * instances read within it, whose attributes are all of them told without any.
 */
static void
sort_pending(Decoder *d, Py_ssize_t mark, PyObject *owner)
{
    for (Py_ssize_t i = mark; i < d->pending_count; i++) {
        if (d->pending[i].owner != owner) return;
    }
    for (Py_ssize_t i = mark + 1; i < d->pending_count; i++) {
        Pending item = d->pending[i];
        Py_ssize_t at = i;
        while (at > mark && pending_index(&d->pending[at - 1]) > pending_index(&item)) {
            d->pending[at] = d->pending[at - 1];
            at--;
        }
        d->pending[at] = item;
    }
}

/*
 * What was kept pending since `count` dropped - the reading which added it was given up,
 * and the instances it was kept for are gone with it. Wherever the decoder backtracks it
 * has to do this, or applying the rest would write into a freed instance.
 */
static void
rollback_pending(Decoder *d, Py_ssize_t count)
{
    for (Py_ssize_t i = count; i < d->pending_count; i++) {
        if (d->pending[i].kind == PENDING_VALIDATE) Py_DECREF(d->pending[i].validate.value);
    }
    d->pending_count = count;
}

static void
release_pending(Decoder *d)
{
    rollback_pending(d, 0);
    PyMem_Free(d->pending);
    d->pending = NULL;
}

static inline void
skip_whitespace(Decoder *d)
{
    while (d->p < d->end && (*d->p == ' ' || *d->p == '\t' || *d->p == '\n' || *d->p == '\r')) d->p++;
}

/* NULL without an error set is the decoder declining the input - NULL with one is a failure */
static PyObject *decode_any(Decoder *d);
static PyObject *decode_spec(Decoder *d, Spec *spec);

/* a failed validation declines - the standard library reads it again, which reports it with its position */
static PyObject *
decline_failure(void)
{
    if (PyErr_ExceptionMatches(PyExc_Exception)) PyErr_Clear();
    return NULL;
}

/* the bytes of a string, up to its closing quote - 0 when it is not one this reads */
static int
string_span(Decoder *d, const char **start, Py_ssize_t *length, int *escaped)
{
    if (d->p >= d->end || *d->p != '"') return 0;
    d->p++;
    *start = d->p;
    *escaped = 0;
    while (d->p < d->end) {
        unsigned char c = (unsigned char)*d->p;
        if (c == '"') {
            *length = d->p - *start;
            d->p++;
            return 1;
        }
        if (c < 0x20) return 0;  /* a control character is not allowed unescaped */
        if (c == '\\') {
            *escaped = 1;
            d->p++;
            if (d->p >= d->end) return 0;
        }
        d->p++;
    }
    return 0;
}

/* the text of a string as the document spells it - declined when it is not UTF-8 */
static PyObject *
decoded_span(const char *start, Py_ssize_t length)
{
    PyObject *text = PyUnicode_DecodeUTF8(start, length, NULL);
    if (text == NULL && PyErr_ExceptionMatches(PyExc_UnicodeDecodeError)) PyErr_Clear();  /* json.loads says what is wrong */
    return text;
}

/* a string with escapes resolved - NULL without an error when one of them is not valid */
static PyObject *
unescape_string(PyObject *escaped)
{
    Py_ssize_t length = PyUnicode_GET_LENGTH(escaped);
    int kind = PyUnicode_KIND(escaped);
    const void *data = PyUnicode_DATA(escaped);
    Py_UCS4 *buffer = PyMem_Malloc((size_t)(length + 1) * sizeof(Py_UCS4));
    if (buffer == NULL) return PyErr_NoMemory();
    Py_ssize_t count = 0;
    Py_ssize_t p = 0;
    while (p < length) {
        Py_UCS4 c = PyUnicode_READ(kind, data, p);
        if (c != '\\') {
            buffer[count++] = c;
            p++;
            continue;
        }
        p++;  /* the escape, which is known to have a character after it */
        switch (PyUnicode_READ(kind, data, p)) {
        case '"': buffer[count++] = '"'; p++; break;
        case '\\': buffer[count++] = '\\'; p++; break;
        case '/': buffer[count++] = '/'; p++; break;
        case 'b': buffer[count++] = '\b'; p++; break;
        case 'f': buffer[count++] = '\f'; p++; break;
        case 'n': buffer[count++] = '\n'; p++; break;
        case 'r': buffer[count++] = '\r'; p++; break;
        case 't': buffer[count++] = '\t'; p++; break;
        case 'u': {
            Py_UCS4 point = 0;
            if (length - p < 5) goto invalid;
            for (int i = 1; i <= 4; i++) {
                Py_UCS4 h = PyUnicode_READ(kind, data, p + i);
                point <<= 4;
                if (h >= '0' && h <= '9') point |= h - '0';
                else if (h >= 'a' && h <= 'f') point |= h - 'a' + 10;
                else if (h >= 'A' && h <= 'F') point |= h - 'A' + 10;
                else goto invalid;
            }
            p += 5;
            if (point >= 0xd800 && point <= 0xdbff && length - p >= 6
                && PyUnicode_READ(kind, data, p) == '\\' && PyUnicode_READ(kind, data, p + 1) == 'u') {
                Py_UCS4 low = 0;
                int valid = 1;
                for (int i = 2; i <= 5 && valid; i++) {
                    Py_UCS4 h = PyUnicode_READ(kind, data, p + i);
                    low <<= 4;
                    if (h >= '0' && h <= '9') low |= h - '0';
                    else if (h >= 'a' && h <= 'f') low |= h - 'a' + 10;
                    else if (h >= 'A' && h <= 'F') low |= h - 'A' + 10;
                    else valid = 0;
                }
                if (valid && low >= 0xdc00 && low <= 0xdfff) {
                    point = 0x10000 + (((point - 0xd800) << 10) | (low - 0xdc00));
                    p += 6;
                }
            }
            buffer[count++] = point;  /* a lone surrogate is kept, as json.loads keeps it */
            break;
        }
        default:
            goto invalid;
        }
    }
    PyObject *text = PyUnicode_FromKindAndData(PyUnicode_4BYTE_KIND, buffer, count);
    PyMem_Free(buffer);
    return text;
invalid:
    PyMem_Free(buffer);
    return NULL;
}

static PyObject *
decode_string(Decoder *d)
{
    const char *start;
    Py_ssize_t length;
    int escaped;
    if (!string_span(d, &start, &length, &escaped)) return NULL;
    PyObject *text = decoded_span(start, length);
    if (text == NULL || !escaped) return text;
    PyObject *unescaped = unescape_string(text);
    Py_DECREF(text);
    return unescaped;
}

/* the attribute a key names, told by its bytes where they are spelled plainly - -1 for none */
static Py_ssize_t
field_for_span(CompiledPlan *plan, const char *start, Py_ssize_t length, int escaped)
{
    if (!escaped) return field_for_bytes(plan, start, length);
    PyObject *key = decoded_span(start, length);
    if (key != NULL && escaped) {
        PyObject *unescaped = unescape_string(key);
        Py_DECREF(key);
        key = unescaped;
    }
    if (key == NULL) return -1;
    Py_ssize_t index = field_for_key(plan, key);
    Py_DECREF(key);
    return index;
}

/* where the number which starts at `start` ends - NULL when it is not one json spells */
static const char *
number_end(const char *start, const char *end, int *is_float)
{
    const char *p = start;
    *is_float = 0;
    if (p < end && *p == '-') p++;
    if (p >= end) return NULL;
    if (*p == '0') {
        p++;
        if (p < end && *p >= '0' && *p <= '9') return NULL;  /* no leading zeros */
    } else if (*p >= '1' && *p <= '9') {
        while (p < end && *p >= '0' && *p <= '9') p++;
    } else {
        return NULL;
    }
    if (p < end && *p == '.') {
        const char *digits = ++p;
        while (p < end && *p >= '0' && *p <= '9') p++;
        if (p == digits) return NULL;
        *is_float = 1;
    }
    if (p < end && (*p == 'e' || *p == 'E')) {
        p++;
        if (p < end && (*p == '+' || *p == '-')) p++;
        const char *digits = p;
        while (p < end && *p >= '0' && *p <= '9') p++;
        if (p == digits) return NULL;
        *is_float = 1;
    }
    return p;
}

/* the double a float spelled by the text is - 1 with it in `parsed`, 0 for one beyond the
 * range of a double, which json spells no other way and is declined so that the standard
 * library is to say so, -1 with an error set */
static int
parse_finite_double(const char *start, Py_ssize_t length, double *parsed)
{
    char small[64];
    char *text = length < (Py_ssize_t)sizeof(small) ? small : PyMem_Malloc((size_t)length + 1);
    if (text == NULL) {
        PyErr_NoMemory();
        return -1;
    }
    memcpy(text, start, (size_t)length);
    text[length] = '\0';
    *parsed = PyOS_string_to_double(text, NULL, NULL);  /* beyond the range it is infinite */
    if (text != small) PyMem_Free(text);
    if (*parsed == -1.0 && PyErr_Occurred()) return -1;
    return isfinite(*parsed) ? 1 : 0;
}

static PyObject *
decode_number(Decoder *d)
{
    const char *start = d->p;
    int is_float;
    const char *p = number_end(start, d->end, &is_float);
    if (p == NULL) return NULL;
    Py_ssize_t length = p - start;
    if (!is_float && length <= 18) {  /* what fits a machine word for sure, read in place */
        const char *q = start;
        int negative = *q == '-';
        if (negative) q++;
        long long magnitude = 0;
        for (; q < p; q++) magnitude = magnitude * 10 + (*q - '0');
        d->p = p;
        return PyLong_FromLongLong(negative ? -magnitude : magnitude);
    }
    if (is_float) {
        double parsed;
        if (parse_finite_double(start, length, &parsed) <= 0) return NULL;
        d->p = p;
        return PyFloat_FromDouble(parsed);
    }
    char small[64];
    char *text = length < (Py_ssize_t)sizeof(small) ? small : PyMem_Malloc((size_t)length + 1);
    if (text == NULL) return PyErr_NoMemory();
    memcpy(text, start, (size_t)length);
    text[length] = '\0';
    PyObject *number = PyLong_FromString(text, NULL, 10);
    if (text != small) PyMem_Free(text);
    d->p = p;
    return number;
}

static int
match_word(Decoder *d, const char *word, Py_ssize_t length)
{
    if (d->end - d->p < length || memcmp(d->p, word, (size_t)length) != 0) return 0;
    d->p += length;
    return 1;
}

static PyObject *
decode_array(Decoder *d)
{
    d->p++;  /* [ */
    PyObject *list = PyList_New(0);
    if (list == NULL) return NULL;
    skip_whitespace(d);
    if (d->p < d->end && *d->p == ']') {
        d->p++;
        return list;
    }
    for (;;) {
        skip_whitespace(d);
        PyObject *element = decode_any(d);
        if (element == NULL || PyList_Append(list, element) < 0) {
            Py_XDECREF(element);
            Py_DECREF(list);
            return NULL;
        }
        Py_DECREF(element);
        skip_whitespace(d);
        if (d->p < d->end && *d->p == ',') {
            d->p++;
            continue;
        }
        if (d->p < d->end && *d->p == ']') {
            d->p++;
            return list;
        }
        Py_DECREF(list);
        return NULL;
    }
}

static PyObject *
decode_object(Decoder *d)
{
    d->p++;  /* { */
    PyObject *dict = PyDict_New();
    if (dict == NULL) return NULL;
    skip_whitespace(d);
    if (d->p < d->end && *d->p == '}') {
        d->p++;
        return dict;
    }
    for (;;) {
        skip_whitespace(d);
        PyObject *key = decode_string(d);
        if (key == NULL) goto fail;
        skip_whitespace(d);
        if (d->p >= d->end || *d->p != ':') {
            Py_DECREF(key);
            goto fail;
        }
        d->p++;
        skip_whitespace(d);
        PyObject *value = decode_any(d);
        Py_ssize_t before = PyDict_GET_SIZE(dict);
        if (value == NULL || PyDict_SetItem(dict, key, value) < 0) {  /* the last of a repeated key stays */
            Py_DECREF(key);
            Py_XDECREF(value);
            goto fail;
        }
        if (PyDict_GET_SIZE(dict) == before) d->repeated = 1;  /* replaced - which alternative fits may depend on it */
        Py_DECREF(key);
        Py_DECREF(value);
        skip_whitespace(d);
        if (d->p < d->end && *d->p == ',') {
            d->p++;
            continue;
        }
        if (d->p < d->end && *d->p == '}') {
            d->p++;
            return dict;
        }
        goto fail;
    }
fail:
    Py_DECREF(dict);
    return NULL;
}

static PyObject *
decode_any_unbounded(Decoder *d)
{
    if (d->p >= d->end) return NULL;
    switch (*d->p) {
    case '{': return decode_object(d);
    case '[': return decode_array(d);
    case '"': return decode_string(d);
    case 't': return match_word(d, "true", 4) ? Py_NewRef(Py_True) : NULL;
    case 'f': return match_word(d, "false", 5) ? Py_NewRef(Py_False) : NULL;
    case 'n': return match_word(d, "null", 4) ? Py_NewRef(Py_None) : NULL;
    default:
        return decode_number(d);
    }
}

static PyObject *
decode_any(Decoder *d)
{
    /* deeper than Python goes is for json.loads, which says so */
    if (d->depth >= d->limit) return NULL;
    if (Py_EnterRecursiveCall(" while decoding json")) return NULL;
    d->depth++;
    PyObject *result = decode_any_unbounded(d);
    d->depth--;
    Py_LeaveRecursiveCall();
    return result;
}

/*
 * A value which nothing reads - the one of a key which is not an attribute - is walked
 * over without building anything, and has to be what the standard library reads: any of it
 * which is not json, a string with an escape which is not valid or which is not UTF-8
 * included, declines the document the way reading it would.
 */
static int skip_value(Decoder *d);

static int
valid_utf8(const char *text, Py_ssize_t length)
{
    const unsigned char *s = (const unsigned char *)text;
    Py_ssize_t i = 0;
    while (i < length) {
        unsigned char c = s[i];
        if (c < 0x80) {
            i++;
            continue;
        }
        Py_ssize_t follow;  /* the continuation bytes, the first of which may have a narrower range */
        unsigned char low = 0x80;
        unsigned char high = 0xbf;
        if (c >= 0xc2 && c <= 0xdf) {
            follow = 1;
        } else if (c >= 0xe0 && c <= 0xef) {
            follow = 2;
            if (c == 0xe0) low = 0xa0;
            if (c == 0xed) high = 0x9f;  /* no surrogates */
        } else if (c >= 0xf0 && c <= 0xf4) {
            follow = 3;
            if (c == 0xf0) low = 0x90;
            if (c == 0xf4) high = 0x8f;
        } else {
            return 0;
        }
        if (length - i <= follow || s[i + 1] < low || s[i + 1] > high) return 0;
        for (Py_ssize_t k = 2; k <= follow; k++) {
            if ((s[i + k] & 0xc0) != 0x80) return 0;
        }
        i += follow + 1;
    }
    return 1;
}

/* whether the bytes between the quotes of a string are text with escapes which json has */
static int
valid_string(const char *text, Py_ssize_t length, int escaped)
{
    if (!valid_utf8(text, length)) return 0;
    if (!escaped) return 1;
    for (Py_ssize_t i = 0; i < length; i++) {
        if (text[i] != '\\') continue;
        i++;  /* the character after it exists - the span of a string ends at an unescaped quote */
        switch (text[i]) {
        case '"': case '\\': case '/': case 'b': case 'f': case 'n': case 'r': case 't':
            break;
        case 'u':
            if (length - i < 5) return 0;
            for (int k = 1; k <= 4; k++) {
                char h = text[i + k];
                if (!((h >= '0' && h <= '9') || (h >= 'a' && h <= 'f') || (h >= 'A' && h <= 'F'))) return 0;
            }
            i += 4;
            break;
        default:
            return 0;
        }
    }
    return 1;
}

static int
skip_string(Decoder *d)
{
    const char *start;
    Py_ssize_t length;
    int escaped;
    return string_span(d, &start, &length, &escaped) && valid_string(start, length, escaped);
}

static int
skip_array(Decoder *d)
{
    d->p++;  /* [ */
    skip_whitespace(d);
    if (d->p < d->end && *d->p == ']') {
        d->p++;
        return 1;
    }
    for (;;) {
        skip_whitespace(d);
        if (!skip_value(d)) return 0;
        skip_whitespace(d);
        if (d->p < d->end && *d->p == ',') {
            d->p++;
            continue;
        }
        if (d->p < d->end && *d->p == ']') {
            d->p++;
            return 1;
        }
        return 0;
    }
}

static int
skip_object(Decoder *d)
{
    d->p++;  /* { */
    skip_whitespace(d);
    if (d->p < d->end && *d->p == '}') {
        d->p++;
        return 1;
    }
    for (;;) {
        skip_whitespace(d);
        if (!skip_string(d)) return 0;
        skip_whitespace(d);
        if (d->p >= d->end || *d->p != ':') return 0;
        d->p++;
        skip_whitespace(d);
        if (!skip_value(d)) return 0;
        skip_whitespace(d);
        if (d->p < d->end && *d->p == ',') {
            d->p++;
            continue;
        }
        if (d->p < d->end && *d->p == '}') {
            d->p++;
            return 1;
        }
        return 0;
    }
}

/* whether an integer of that many digits may be more than int() reads - which the standard
 * library refuses to read, so a document holding one is for it to report. 640 is the least
 * limit there can be other than none, so any number up to it is read; the limit itself is
 * not asked for, as it is an attribute of the user and asking would run code mid-parse */
static int
integer_too_long(Py_ssize_t digits)
{
    return digits > 640;
}

static int
skip_value_unbounded(Decoder *d)
{
    if (d->p >= d->end) return 0;
    switch (*d->p) {
    case '{': return skip_object(d);
    case '[': return skip_array(d);
    case '"': return skip_string(d);
    case 't': return match_word(d, "true", 4);
    case 'f': return match_word(d, "false", 5);
    case 'n': return match_word(d, "null", 4);
    default: {
        int is_float;
        const char *end = number_end(d->p, d->end, &is_float);
        if (end == NULL) return 0;
        double parsed;
        if (is_float && parse_finite_double(d->p, end - d->p, &parsed) <= 0) {
            if (PyErr_Occurred()) PyErr_Clear();  /* declined all the same, json.loads says why */
            return 0;
        }
        if (!is_float && integer_too_long(end - d->p - (*d->p == '-'))) return 0;
        d->p = end;
        return 1;
    }
    }
}

/* 0 for a value which is not read, with an error set when it is too deep to be */
static int
skip_value(Decoder *d)
{
    if (d->depth >= d->limit) return 0;
    if (Py_EnterRecursiveCall(" while decoding json")) return 0;
    d->depth++;
    int result = skip_value_unbounded(d);
    d->depth--;
    Py_LeaveRecursiveCall();
    return result;
}

static PyObject *decode_struct_unbounded(Decoder *d, PyTypeObject *type);

static PyObject *
decode_struct(Decoder *d, PyTypeObject *type)
{
    if (d->depth >= d->limit) return NULL;
    if (Py_EnterRecursiveCall(" while decoding json")) return NULL;
    d->depth++;
    PyObject *result = decode_struct_unbounded(d, type);
    d->depth--;
    Py_LeaveRecursiveCall();
    return result;
}

/* an instance read from an object - declined before anything is consumed when the class
 * is not read here, declined after when the object does not fit it */
static PyObject *
decode_struct_unbounded(Decoder *d, PyTypeObject *type)
{
    CompiledPlan *plan = PLAN_OF(type);
    if (plan == NULL || !constructs_natively(type)) return NULL;
    if (d->p >= d->end || *d->p != '{') return NULL;
    d->p++;
    /* what is kept pending from here on is kept for this instance and those within it -
     * if reading it fails, all of it is dropped before the instance is freed */
    Py_ssize_t pending_mark = d->pending_count;

    PyObject *self = type->tp_alloc(type, 0);
    if (self == NULL) return NULL;
    PyObject **items = ITEMS(self);
    char stack[FAST_MAX_FIELDS] = {0};
    char *given = plan->count <= FAST_MAX_FIELDS ? stack : PyMem_Calloc((size_t)plan->count, 1);
    if (given == NULL) {
        Py_DECREF(self);
        return PyErr_NoMemory();
    }

    skip_whitespace(d);
    if (d->p < d->end && *d->p == '}') {
        d->p++;
    } else {
        for (;;) {
            skip_whitespace(d);
            const char *key_start;
            Py_ssize_t key_length;
            int key_escaped;
            if (!string_span(d, &key_start, &key_length, &key_escaped)) goto fail;
            Py_ssize_t index = field_for_span(plan, key_start, key_length, key_escaped);
            if (index < 0) {
                if (PyErr_Occurred()) goto fail;  /* telling the key failed - it is not that it names nothing */
                /* not an attribute - read past, with its value, when those are left out. The key
                 * is told for one, or for a spelling which is not valid, by it being found nowhere */
                if (!d->ignore_extra || !valid_string(key_start, key_length, key_escaped)) goto fail;
                skip_whitespace(d);
                if (d->p >= d->end || *d->p != ':') goto fail;
                d->p++;
                skip_whitespace(d);
                if (!skip_value(d)) goto fail;
                goto next;
            }
            if (given[index]) {
                d->repeated = 1;
                goto fail;
            }
            given[index] = 1;
            skip_whitespace(d);
            if (d->p >= d->end || *d->p != ':') goto fail;
            d->p++;
            skip_whitespace(d);

            FieldPlan *field = &plan->fields[index];
            if (field_pure(field)) {
                PyObject *value = decode_spec(d, field->spec);
                if (value == NULL) goto fail;
                ITEM_STORE(items, index, value);
            } else {
                /* code of the user validates - once the document is known to be right */
                PyObject *raw = decode_any(d);
                if (raw == NULL) goto fail;
                if (!add_pending_validate(d, self, index, field->spec, raw)) {
                    Py_DECREF(raw);
                    goto fail;
                }
            }

        next:
            skip_whitespace(d);
            if (d->p < d->end && *d->p == ',') {
                d->p++;
                continue;
            }
            if (d->p < d->end && *d->p == '}') {
                d->p++;
                break;
            }
            goto fail;
        }
    }

    for (Py_ssize_t i = 0; i < plan->count; i++) {
        if (given[i]) continue;
        FieldPlan *field = &plan->fields[i];
        if (field_cached(field) != NULL) {
            ITEM_STORE(items, i, Py_NewRef(field_cached(field)));
        } else if (field_constant(field) && field_pure(field)) {
            /* the same every time, with nothing of the user to validate it - one which fails
             * is a missing attribute, which refuses the document before any code has run */
            PyObject *validated = field_default(field);
            if (validated == NULL) {
                decline_failure();
                goto fail;
            }
            ITEM_STORE(items, i, validated);
        } else {
            /* the default is computed - once the document is known to be right */
            if (!add_pending_compute(d, self, i)) goto fail;
        }
    }
    if (given != stack) PyMem_Free(given);
    if (d->pending_count > pending_mark + 1) sort_pending(d, pending_mark, self);
    /* an instance with a value bound later - of its own, or of one within it - is let go
     * of by the collector once all of them are bound, after those within it, which are
     * kept for it before it, being read first. Before then it holds them unfinished */
    if (d->pending_count == pending_mark) {
        finish_construction(self);
    } else if (!add_pending_finish(d, self)) {
        rollback_pending(d, pending_mark);
        Py_DECREF(self);
        return NULL;
    }
    return self;

fail:
    if (given != stack) PyMem_Free(given);
    rollback_pending(d, pending_mark);
    Py_DECREF(self);
    return NULL;
}

/* an array read as a tuple of what its elements are accepted as - the elements are gathered
 * on the stack, or in memory growing past it, and the tuple is made once, at their count */
#define SHORT_ARRAY 32

static PyObject *
decode_sequence(Decoder *d, Spec *element_spec)
{
    d->p++;  /* [ */
    PyObject *stack[SHORT_ARRAY];
    PyObject **elements = stack;
    Py_ssize_t capacity = SHORT_ARRAY;
    Py_ssize_t count = 0;
    skip_whitespace(d);
    if (d->p < d->end && *d->p == ']') {
        d->p++;
        return PyTuple_New(0);
    }
    for (;;) {
        skip_whitespace(d);
        PyObject *element = decode_spec(d, element_spec);
        if (element == NULL) goto fail;
        if (count == capacity) {
            capacity *= 2;
            PyObject **grown = elements == stack ? PyMem_Malloc((size_t)capacity * sizeof(PyObject *))
                                                 : PyMem_Realloc(elements, (size_t)capacity * sizeof(PyObject *));
            if (grown == NULL) {
                Py_DECREF(element);
                PyErr_NoMemory();
                goto fail;
            }
            if (elements == stack) memcpy(grown, stack, sizeof(stack));
            elements = grown;
        }
        elements[count++] = element;
        skip_whitespace(d);
        if (d->p < d->end && *d->p == ',') {
            d->p++;
            continue;
        }
        if (d->p < d->end && *d->p == ']') {
            d->p++;
            break;
        }
        goto fail;
    }
    PyObject *tuple = PyTuple_New(count);
    if (tuple == NULL) goto fail;
    for (Py_ssize_t i = 0; i < count; i++) PyTuple_SET_ITEM(tuple, i, elements[i]);
    if (elements != stack) PyMem_Free(elements);
    return tuple;

fail:
    for (Py_ssize_t i = 0; i < count; i++) Py_DECREF(elements[i]);
    if (elements != stack) PyMem_Free(elements);
    return NULL;
}

/* an object read as the Map of what its keys and values are accepted as */
static PyObject *
decode_mapping(Decoder *d, Spec *spec)
{
    d->p++;  /* { */
    PyObject *dict = PyDict_New();
    if (dict == NULL) return NULL;
    skip_whitespace(d);
    if (d->p < d->end && *d->p == '}') {
        d->p++;
    } else {
        for (;;) {
            skip_whitespace(d);
            PyObject *key = decode_string(d);
            if (key == NULL) goto fail;
            PyObject *checked_key = validate_spec(d->state, spec->children[0], key, d->ignore_extra | VALIDATE_AS_KEY);
            Py_DECREF(key);
            if (checked_key == NULL) {
                decline_failure();
                goto fail;
            }
            skip_whitespace(d);
            if (d->p >= d->end || *d->p != ':') {
                Py_DECREF(checked_key);
                goto fail;
            }
            d->p++;
            skip_whitespace(d);
            PyObject *value = decode_spec(d, spec->children[1]);
            Py_ssize_t before = PyDict_GET_SIZE(dict);
            if (value == NULL || PyDict_SetItem(dict, checked_key, value) < 0) {  /* the last of a repeated key stays */
                Py_DECREF(checked_key);
                Py_XDECREF(value);
                goto fail;
            }
            Py_DECREF(checked_key);
            Py_DECREF(value);
            if (PyDict_GET_SIZE(dict) == before) {
                /* replaced - what was kept pending for the value let go of would be applied
                 * to an instance which is gone, and which alternative of a union fits may
                 * depend on it: the document is read as json.loads leaves it instead */
                d->repeated = 1;
                goto fail;
            }
            skip_whitespace(d);
            if (d->p < d->end && *d->p == ',') {
                d->p++;
                continue;
            }
            if (d->p < d->end && *d->p == '}') {
                d->p++;
                break;
            }
            goto fail;
        }
    }
    PyObject *mapped = PyObject_CallOneArg(d->state->map, dict);
    Py_DECREF(dict);
    return mapped;

fail:
    Py_DECREF(dict);
    return NULL;
}

/* whether a spec of the kind refuses every object - anything else may accept one its own
 * way, which only validating the object read tells */
static inline int
refuses_objects(int kind)
{
    switch (kind) {
    case SPEC_NONE:
    case SPEC_MISSING:
    case SPEC_LITERAL:
    case SPEC_BOOL:
    case SPEC_INT:
    case SPEC_FLOAT:
    case SPEC_STR:
    case SPEC_BYTES:
    case SPEC_UUID:
    case SPEC_DATETIME:
    case SPEC_DATE:
    case SPEC_TIME:
    case SPEC_TIMEDELTA:
    case SPEC_PATH:
    case SPEC_STR_ENUM:
    case SPEC_INT_ENUM:
    case SPEC_TUPLE:
    case SPEC_OPEN_TUPLE:
    case SPEC_SEQUENCE:
    case SPEC_FUNCTION:
        return 1;
    default:
        return 0;
    }
}

/* whether an object can only be an instance of one of the classes of a union - validating
 * it prefers an alternative accepting it as it is, a mapping, over a class listed before */
static int
objects_are_instances(Spec *spec)
{
    for (Py_ssize_t i = 0; i < spec->count; i++) {
        Spec *alternative = spec->children[i];
        if (alternative->validating != NULL || alternative->verifying != NULL) return 0;
        if (alternative->kind != SPEC_STATE && !refuses_objects(alternative->kind)) return 0;
    }
    return 1;
}

/* whether a union has an alternative of the kind */
static inline int
union_has(Spec *spec, SpecKind kind)
{
    for (Py_ssize_t i = 0; i < spec->count; i++) {
        if (spec->children[i]->kind == kind) return 1;
    }
    return 0;
}

#define REPEAT_SCAN_KEYS 32

/* whether the object at `start` has a key twice, or could have - told by the bytes of its keys,
 * so one spelled with escapes, and an object too long to compare, count as having it */
static int
object_may_repeat_key(Decoder *d, const char *start)
{
    Decoder probe = *d;
    probe.p = start + 1;  /* { */
    const char *keys[REPEAT_SCAN_KEYS];
    Py_ssize_t lengths[REPEAT_SCAN_KEYS];
    Py_ssize_t count = 0;
    skip_whitespace(&probe);
    if (probe.p < probe.end && *probe.p == '}') return 0;
    for (;;) {
        skip_whitespace(&probe);
        const char *key_start;
        Py_ssize_t key_length;
        int key_escaped;
        if (!string_span(&probe, &key_start, &key_length, &key_escaped)) return 1;
        if (key_escaped || count == REPEAT_SCAN_KEYS) return 1;
        for (Py_ssize_t i = 0; i < count; i++) {
            if (lengths[i] == key_length && memcmp(keys[i], key_start, (size_t)key_length) == 0) return 1;
        }
        keys[count] = key_start;
        lengths[count++] = key_length;
        skip_whitespace(&probe);
        if (probe.p >= probe.end || *probe.p != ':') return 1;
        probe.p++;
        skip_whitespace(&probe);
        if (!skip_value(&probe)) return 1;
        skip_whitespace(&probe);
        if (probe.p < probe.end && *probe.p == ',') {
            probe.p++;
            continue;
        }
        return 0;
    }
}

/* a value read the way the spec accepts it - validated as it is read */
static PyObject *
decode_spec(Decoder *d, Spec *spec)
{
    if (d->p >= d->end) return NULL;
    /* the shapes read directly - only when nothing of the user runs on the raw value */
    if (spec->validating == NULL && spec->verifying == NULL) {
        switch (spec->kind) {
        case SPEC_STATE:
            if (*d->p == '{') {
                const char *start = d->p;
                PyObject *instance = decode_struct(d, (PyTypeObject *)spec->base);
                if (instance != NULL || PyErr_Occurred() || d->p != start) return instance;
            }
            break;
        case SPEC_UNION:
            if (*d->p == 'n' && union_has(spec, SPEC_NONE)) {
                return match_word(d, "null", 4) ? Py_NewRef(Py_None) : NULL;
            }
            if (*d->p == '{' && objects_are_instances(spec)) {
                /* a key repeated outside of this object changes nothing about which of
                 * the alternatives it fits - only one repeated within it is looked for */
                int outside = d->repeated;
                d->repeated = 0;
                int told = 0;
                /* the first class the object fits - the alternatives are tried in order */
                for (Py_ssize_t i = 0; i < spec->count; i++) {
                    Spec *alternative = spec->children[i];
                    if (alternative->kind != SPEC_STATE) continue;
                    const char *start = d->p;
                    /* a failed alternative dropped what it kept pending itself */
                    PyObject *instance = decode_struct(d, (PyTypeObject *)alternative->base);
                    if (d->repeated) {
                        /* a repeated key makes what an alternative read differ from what
                         * the document says - the document is what decides, the mapping
                         * json.loads builds */
                        Py_XDECREF(instance);
                        return NULL;
                    }
                    if (instance != NULL || PyErr_Occurred()) {
                        d->repeated = outside;
                        return instance;
                    }
                    if (d->p == start) break;  /* a class which is not read here */
                    if (d->ignore_extra && !told) {
                        /* a key which is left out is not looked for when repeated, so what a
                         * failed alternative did not reach could be, by the next one, a key
                         * json.loads keeps the last of - the document decides */
                        told = 1;
                        if (object_may_repeat_key(d, start)) {
                            d->repeated = 1;
                            return NULL;
                        }
                    }
                    d->p = start;
                }
                d->repeated = outside;
            }
            break;
        case SPEC_SEQUENCE:
            if (*d->p == '[') return decode_sequence(d, spec->children[0]);
            break;
        case SPEC_MAPPING:
            if (*d->p == '{') return decode_mapping(d, spec);
            break;
        default:
            break;
        }
    }

    /* anything else is read as it is and validated */
    PyObject *raw = decode_any(d);
    if (raw == NULL) return NULL;
    PyObject *validated = validate_spec(d->state, spec, raw, d->ignore_extra);
    Py_DECREF(raw);
    return validated != NULL ? validated : decline_failure();
}

/* the value kept pending for an attribute, validated or computed - a new reference */
static PyObject *
pending_value(Decoder *d, const Pending *item)
{
    switch (item->kind) {
        case PENDING_VALIDATE:
            return validate_spec(d->state, item->validate.spec, item->validate.value, d->ignore_extra);
        case PENDING_COMPUTE:
            return field_default(&PLAN_OF(Py_TYPE(item->owner))->fields[item->compute.index]);
        case PENDING_FINISH:
            break;
    }
    Py_UNREACHABLE();
}

/* what was kept pending, in the order of the attributes - 1 when all of it is applied, and -1 with
 * the failure of the first which fails, reported at its attribute as validating the instance
 * reports it: the code which ran for the ones before it is not to run again, by the document
 * being read once more */
static int
apply_pending(Decoder *d)
{
    for (Py_ssize_t i = 0; i < d->pending_count; i++) {
        Pending *item = &d->pending[i];
        if (item->kind == PENDING_FINISH) continue;
        Py_ssize_t index = pending_index(item);
        PyObject *validated = pending_value(d, item);
        if (validated == NULL) {
            PyTypeObject *type = Py_TYPE(item->owner);
            report_failure(d->state, type, NULL, PLAN_OF(type)->fields[index].name);
            return -1;
        }
        PyObject *previous = ITEMS(item->owner)[index];
        ITEM_STORE(ITEMS(item->owner), index, validated);
        Py_XDECREF(previous);
    }
    /* the instances bound late are let go of by the collector now, where they can be -
     * those within another first, in the order they were read to the end */
    for (Py_ssize_t i = 0; i < d->pending_count; i++) {
        if (d->pending[i].kind == PENDING_FINISH) finish_construction(d->pending[i].owner);
    }
    return 1;
}

/*
 * The text of a json document, read in place - NULL without an error when it is not one
 * this reads. Bytes are read as UTF-8, which is what json.loads reads without a mark of
 * another encoding; the strings of the document are decoded one by one, and one which
 * is not UTF-8 declines, so anything else is for json.loads to detect.
 */
static const char *
document_text(PyObject *value, Py_ssize_t *length)
{
    if (PyUnicode_Check(value)) {
        if (PyUnicode_IS_ASCII(value)) {  /* as it is - no UTF-8 of it is kept on the str */
            *length = PyUnicode_GET_LENGTH(value);
            return PyUnicode_DATA(value);
        }
        return PyUnicode_AsUTF8AndSize(value, length);
    }
    if (PyBytes_Check(value)) {
        *length = PyBytes_GET_SIZE(value);
        return PyBytes_AS_STRING(value);
    }
    return NULL;
}

/* validates_itself(cls) - whether a State class declares a `validate` of its own, which
 * `is_plain_state` of Python asks too, so both tell it the same way */
static PyObject *
validates_itself_native(PyObject *mod, PyObject *cls)
{
    ModuleState *state = module_state(mod);
    if (!PyType_Check(cls) || !PyType_IsSubtype((PyTypeObject *)cls, state->struct_type)) {
        PyErr_SetString(PyExc_TypeError, "validates_itself expects a Struct class");
        return NULL;
    }
    int own = validates_itself(state, (PyTypeObject *)cls);
    if (own < 0) return NULL;
    return PyBool_FromLong(own);
}

/* from_json(cls, text, array, ignore_extra) - an instance, or None when the standard library has to read it - or the
 * failure of the code of the user which the document ran, which is not read again */
static PyObject *
from_json_native(PyObject *mod, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 4) {
        PyErr_SetString(PyExc_TypeError, "from_json expects a class, a text, array and ignore_extra");
        return NULL;
    }
    ModuleState *state = module_state(mod);
    PyObject *cls = args[0];
    PyObject *text = args[1];
    int array = PyObject_IsTrue(args[2]);
    if (array < 0) return NULL;
    int ignore_extra = PyObject_IsTrue(args[3]);
    if (ignore_extra < 0) return NULL;
    if (!PyType_Check(cls) || !PyType_IsSubtype((PyTypeObject *)cls, state->struct_type)) {
        PyErr_SetString(PyExc_TypeError, "from_json expects a Struct class");
        return NULL;
    }

    /* the class validates its input - the standard library reads, and it does. one without a plan is not read here */
    CompiledPlan *plan = PLAN_OF((PyTypeObject *)cls);
    if (plan == NULL || plan->validates_itself) Py_RETURN_NONE;

    Py_ssize_t length;
    const char *data = document_text(text, &length);
    if (data == NULL) {
        if (PyErr_Occurred()) {
            if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
            PyErr_Clear();  /* not valid text - json.loads says so */
        }
        Py_RETURN_NONE;
    }

    Decoder decoder = {state, data, data + length, NULL, 0, 0, 0, Py_GetRecursionLimit(), 0, ignore_extra};
    PyObject *result = NULL;
    skip_whitespace(&decoder);
    if (!array) {
        result = decode_struct(&decoder, (PyTypeObject *)cls);
    } else if (decoder.p < decoder.end && *decoder.p == '[') {
        decoder.p++;
        PyObject *list = PyList_New(0);
        if (list != NULL) {
            skip_whitespace(&decoder);
            int closed = 0;
            if (decoder.p < decoder.end && *decoder.p == ']') {
                decoder.p++;
                closed = 1;
            }
            while (!closed) {
                skip_whitespace(&decoder);
                PyObject *element = decode_struct(&decoder, (PyTypeObject *)cls);
                if (element == NULL || PyList_Append(list, element) < 0) {
                    Py_XDECREF(element);
                    Py_CLEAR(list);
                    break;
                }
                Py_DECREF(element);
                skip_whitespace(&decoder);
                if (decoder.p < decoder.end && *decoder.p == ',') {
                    decoder.p++;
                    continue;
                }
                if (decoder.p < decoder.end && *decoder.p == ']') {
                    decoder.p++;
                    closed = 1;
                    continue;
                }
                Py_CLEAR(list);
                break;
            }
            if (list != NULL) {
                result = PyList_AsTuple(list);
                Py_DECREF(list);
            }
        }
    }

    if (result != NULL) {
        skip_whitespace(&decoder);
        if (decoder.p != decoder.end) Py_CLEAR(result);  /* something after the document */
    }
    if (result != NULL && apply_pending(&decoder) <= 0) Py_CLEAR(result);
    release_pending(&decoder);
    if (result == NULL && !PyErr_Occurred()) Py_RETURN_NONE;
    return result;
}

#undef REPEAT_SCAN_KEYS
