/* ------------------------------------------------------------------ spec */

/*
 * What an annotation accepts, as C data. Python resolves the annotations of a class and
 * describes each as a tuple - (kind, annotation, base, validating, verifying, data,
 * children) - which `compile_spec` turns into a tree of these. Every built-in kind
 * validates here, with the messages the Python annotations have always raised with;
 * what runs Python is the code of the user (a Validator, a Verifier, a class validating
 * itself) and the conversions of the standard library.
 *
 * An alias stands for a type which may refer back to it, so it is described lazily: its
 * target is compiled the first time it validates. The numbers of the kinds are exported
 * by the module (`SPEC_*`), where Python reads them - nothing else spells them.
 */
typedef enum {
    SPEC_ANY = 0,
    SPEC_NONE,
    SPEC_MISSING,
    SPEC_LITERAL,      /* data: the tuple of the values */
    SPEC_BOOL,
    SPEC_INT,
    SPEC_FLOAT,
    SPEC_STR,
    SPEC_BYTES,
    SPEC_UUID,
    SPEC_DATETIME,
    SPEC_DATE,
    SPEC_TIME,
    SPEC_TIMEDELTA,
    SPEC_PATH,
    SPEC_STR_ENUM,     /* base: the enum */
    SPEC_INT_ENUM,     /* base: the enum */
    SPEC_TUPLE,        /* children: one per position */
    SPEC_OPEN_TUPLE,   /* data: how many positions lead, children: those, the repeated element, the positions which trail */
    SPEC_SEQUENCE,     /* children: the element */
    SPEC_SET,          /* children: the element */
    SPEC_MAPPING,      /* children: the key, the value */
    SPEC_META,
    SPEC_TYPED_DICT,   /* base: the TypedDict, data: ((key, required), ...), children: one per key */
    SPEC_STATE,        /* base: a State class validating the usual way */
    SPEC_CUSTOM_STATE, /* base: a State class with a validate of its own */
    SPEC_CUSTOM,       /* base: any other class */
    SPEC_FUNCTION,
    SPEC_UNION,        /* children: the alternatives */
    SPEC_VALIDABLE,    /* children: the attribute, validating: what runs on the raw value first */
    SPEC_ALIAS,        /* annotation: the alias, resolved on first use into children[0] */
} SpecKind;

typedef struct Spec {
    SpecKind kind;
    int nested;             /* validates other specs, or instances - guarded against recursion */
    PyObject *annotation;   /* the annotation - its type_name and base word the errors */
    PyObject *base;
    PyObject *validating;   /* NULL for none */
    PyObject *verifying;    /* NULL for none */
    PyObject *data;
    Py_ssize_t count;
    Py_ssize_t leading;     /* an open tuple: how many of the children come before the repeated one */
    struct Spec **children;
    Signature *signature;   /* a function: the calls it has to accept, NULL for any */
    /* an alias met while the target of another is compiled, neither of them owned: the alias
     * whose target it is within, and the one of those standing for the very same annotation -
     * which is what it refers back to, so a recursive alias has one target, whatever the depth */
    struct Spec *enclosing;
    struct Spec *linked;
} Spec;

static void
spec_free(Spec *spec)
{
    if (spec == NULL) return;
    Py_XDECREF(spec->annotation);
    Py_XDECREF(spec->base);
    Py_XDECREF(spec->validating);
    Py_XDECREF(spec->verifying);
    signature_free(spec->signature);
    Py_XDECREF(spec->data);
    if (spec->children != NULL) {
        for (Py_ssize_t i = 0; i < spec->count; i++) spec_free(spec->children[i]);
        PyMem_RawFree(spec->children);
    }
    PyMem_RawFree(spec);
}

static int
spec_traverse(Spec *spec, visitproc visit, void *arg)
{
    if (spec == NULL) return 0;
    Py_VISIT(spec->annotation);
    Py_VISIT(spec->base);
    Py_VISIT(spec->validating);
    Py_VISIT(spec->verifying);
    Py_VISIT(spec->data);
    for (Py_ssize_t i = 0; i < spec->count; i++) {
        int r = spec_traverse(spec->children[i], visit, arg);
        if (r != 0) return r;
    }
    return 0;
}

/* the entries of a description handed over by Python */
#define D_KIND(e) PyTuple_GET_ITEM((e), 0)
#define D_ANNOTATION(e) PyTuple_GET_ITEM((e), 1)
#define D_BASE(e) PyTuple_GET_ITEM((e), 2)
#define D_VALIDATING(e) PyTuple_GET_ITEM((e), 3)
#define D_VERIFYING(e) PyTuple_GET_ITEM((e), 4)
#define D_DATA(e) PyTuple_GET_ITEM((e), 5)
#define D_CHILDREN(e) PyTuple_GET_ITEM((e), 6)

/* whether a description holds what its kind reads - checked once, so nothing validating
 * with the spec has to: the children it indexes, the data and the base it casts */
static int
spec_shaped(ModuleState *state, Spec *spec, Py_ssize_t children)
{
    switch (spec->kind) {
    case SPEC_LITERAL:
        return children == 0 && spec->data != NULL && PyTuple_Check(spec->data);
    case SPEC_STR_ENUM:
    case SPEC_INT_ENUM:
    case SPEC_CUSTOM_STATE:
    case SPEC_CUSTOM:
        return children == 0 && spec->base != NULL;
    case SPEC_STATE:  /* read through its plan, which only a class of the module has */
        return children == 0 && spec->base != NULL && PyType_Check(spec->base)
            && PyType_IsSubtype((PyTypeObject *)spec->base, state->struct_type);
    case SPEC_SEQUENCE:
    case SPEC_SET:
    case SPEC_VALIDABLE:
        return children == 1;
    case SPEC_MAPPING:
        return children == 2;
    case SPEC_TYPED_DICT:
        if (spec->base == NULL || spec->data == NULL || !PyTuple_Check(spec->data)
            || PyTuple_GET_SIZE(spec->data) != children) {
            return 0;
        }
        for (Py_ssize_t i = 0; i < children; i++) {
            PyObject *entry = PyTuple_GET_ITEM(spec->data, i);
            if (!PyTuple_Check(entry) || PyTuple_GET_SIZE(entry) != 2 || !PyUnicode_Check(PyTuple_GET_ITEM(entry, 0))) {
                return 0;
            }
        }
        return 1;
    case SPEC_OPEN_TUPLE: {
        if (spec->data == NULL || !PyLong_CheckExact(spec->data) || children < 1) return 0;
        Py_ssize_t leading = PyLong_AsSsize_t(spec->data);
        if (leading == -1 && PyErr_Occurred()) {
            PyErr_Clear();
            return 0;
        }
        return leading >= 0 && leading < children;
    }
    case SPEC_TUPLE:
    case SPEC_UNION:
        return 1;
    default:
        return children == 0;
    }
}

static Spec *
spec_compile(ModuleState *state, PyObject *description, Spec *enclosing)
{
    if (!PyTuple_Check(description) || PyTuple_GET_SIZE(description) != 7 || !PyLong_Check(D_KIND(description))
        || !PyTuple_Check(D_CHILDREN(description))) {
        PyErr_SetString(PyExc_TypeError, "a spec is described by (kind, annotation, base, validating, verifying, data, children)");
        return NULL;
    }
    Spec *spec = PyMem_RawCalloc(1, sizeof(Spec));
    if (spec == NULL) {
        PyErr_NoMemory();
        return NULL;
    }
    long kind = PyLong_AsLong(D_KIND(description));
    if (kind < SPEC_ANY || kind > SPEC_ALIAS) {
        if (!PyErr_Occurred()) PyErr_Format(PyExc_ValueError, "unknown spec kind %ld", kind);
        PyMem_RawFree(spec);
        return NULL;
    }
    spec->kind = (SpecKind)kind;
    spec->annotation = Py_NewRef(D_ANNOTATION(description));
    spec->base = D_BASE(description) == Py_None ? NULL : Py_NewRef(D_BASE(description));
    spec->validating = D_VALIDATING(description) == Py_None ? NULL : Py_NewRef(D_VALIDATING(description));
    spec->verifying = D_VERIFYING(description) == Py_None ? NULL : Py_NewRef(D_VERIFYING(description));
    spec->data = D_DATA(description) == Py_None ? NULL : Py_NewRef(D_DATA(description));
    PyObject *children = D_CHILDREN(description);
    Py_ssize_t n = PyTuple_GET_SIZE(children);
    if (!spec_shaped(state, spec, n)) {
        PyErr_Format(PyExc_TypeError, "a spec of kind %d is described by something else", spec->kind);
        spec_free(spec);
        return NULL;
    }
    if (spec->kind == SPEC_OPEN_TUPLE) spec->leading = PyLong_AsSsize_t(spec->data);  /* shaped above */
    if ((spec->kind == SPEC_STR_ENUM || spec->kind == SPEC_INT_ENUM) && spec->data == NULL) {
        /* the members by value, what `EnumType.__call__` looks up first - held as it is, so
         * members added later are seen too */
        PyObject *members;
        if (PyObject_GetOptionalAttrString(spec->base, "_value2member_map_", &members) < 0) {
            spec_free(spec);
            return NULL;
        }
        if (members != NULL && PyDict_CheckExact(members)) spec->data = members;
        else Py_XDECREF(members);
    }
    if (spec->kind == SPEC_FUNCTION && spec->data != NULL) {
        spec->signature = signature_compile(spec->data);
        if (spec->signature == NULL) {
            spec_free(spec);
            return NULL;
        }
    }
    /* an alias keeps room for its target, which is compiled when it is first used */
    Py_ssize_t room = spec->kind == SPEC_ALIAS ? 1 : n;
    if (room > 0) {
        spec->children = PyMem_RawCalloc((size_t)room, sizeof(Spec *));
        if (spec->children == NULL) {
            PyErr_NoMemory();
            spec_free(spec);
            return NULL;
        }
    }
    spec->count = room;  /* the target of an alias counts from the start, NULL until published */
    if (spec->kind == SPEC_ALIAS) {
        spec->enclosing = enclosing;
        for (Spec *outer = enclosing; outer != NULL && spec->linked == NULL; outer = outer->enclosing) {
            if (outer->annotation == spec->annotation) spec->linked = outer;
        }
    }
    spec->nested = n > 0 || spec->kind == SPEC_ALIAS || spec->kind == SPEC_STATE || spec->kind == SPEC_CUSTOM_STATE
        || spec->kind == SPEC_CUSTOM || spec->kind == SPEC_META;
    for (Py_ssize_t i = 0; i < n; i++) {
        spec->children[i] = spec_compile(state, PyTuple_GET_ITEM(children, i), enclosing);
        if (spec->children[i] == NULL) {
            spec_free(spec);
            return NULL;
        }
    }
    return spec;
}

#undef D_KIND
#undef D_ANNOTATION
#undef D_BASE
#undef D_VALIDATING
#undef D_VERIFYING
#undef D_DATA
#undef D_CHILDREN

/* the object owning a spec - what the collector sees the annotations through */
static int
spec_object_traverse(PyObject *self, visitproc visit, void *arg)
{
    Py_VISIT(Py_TYPE(self));
    return spec_traverse(((SpecObject *)self)->spec, visit, arg);
}

static int
spec_object_clear(PyObject *self)
{
    Spec *spec = ((SpecObject *)self)->spec;
    ((SpecObject *)self)->spec = NULL;
    spec_free(spec);
    return 0;
}

static void
spec_object_dealloc(PyObject *self)
{
    PyTypeObject *tp = Py_TYPE(self);
    PyObject_GC_UnTrack(self);
    spec_object_clear(self);
    tp->tp_free(self);
    Py_DECREF(tp);
}

/* compile_spec(description) - a spec as C data, owned by the object returned */
static PyObject *
compile_spec(PyObject *mod, PyObject *description)
{
    ModuleState *state = module_state(mod);
    Spec *spec = spec_compile(state, description, NULL);
    if (spec == NULL) return NULL;
    PyObject *self = state->spec_type->tp_alloc(state->spec_type, 0);
    if (self == NULL) {
        spec_free(spec);
        return NULL;
    }
    ((SpecObject *)self)->spec = spec;
    return self;
}

static inline Spec *
spec_of(ModuleState *state, PyObject *object)
{
    if (!Py_IS_TYPE(object, state->spec_type) || ((SpecObject *)object)->spec == NULL) {
        PyErr_SetString(PyExc_TypeError, "expected a compiled spec");
        return NULL;
    }
    return ((SpecObject *)object)->spec;
}

/* ------------------------------------------------------------ messages */

/* what a value is reported as - the name of its type, or a sentinel itself, which is its
 * own type (`Missing` above all), as the type of every sentinel is the same - a new reference */
static PyObject *
reported_type(PyObject *value)
{
    if (PySentinel_CheckExact(value)) return PyObject_Repr(value);
    return PyUnicode_FromString(Py_TYPE(value)->tp_name);
}

static PyObject *
type_error(const char *expected, PyObject *value)
{
    PyObject *reported = reported_type(value);
    if (reported == NULL) return NULL;
    PyErr_Format(PyExc_TypeError, "'%U' is not matching expected type of '%s'", reported, expected);
    Py_DECREF(reported);
    return NULL;
}

/* the same, with the expected type spelled the way the class is */
static PyObject *
type_error_of(PyObject *expected, PyObject *value)
{
    PyObject *reported = reported_type(value);
    if (reported == NULL) return NULL;
    PyErr_Format(PyExc_TypeError, "'%U' is not matching expected type of '%S'", reported, expected);
    Py_DECREF(reported);
    return NULL;
}

/* a ValueError raised from the error set, which it replaces */
static PyObject *
value_error_from(const char *message)
{
    PyObject *cause = PyErr_GetRaisedException();
    PyErr_SetString(PyExc_ValueError, message);
    if (cause != NULL) {
        PyObject *exc = PyErr_GetRaisedException();
        PyException_SetCause(exc, cause);  /* steals the cause */
        PyErr_SetRaisedException(exc);
    }
    return NULL;
}

/*
 * Reporting a failure from the position it happened at - the one place which does it, so every
 * reporter follows the same protocol: the error set is taken (and so no error is set) before
 * anything which can run Python code is called. Formatting a key with %S or %R runs its
 * __str__ or __repr__ - and the checks of signals which come with it, which run a scheduled
 * garbage collection, and that reports and clears an error found set. Reporters take the
 * error first, build the segment after, and hand both over here.
 *
 * Takes both references, the segment may be NULL when building it failed, with that error
 * set. A failure which is an Exception is not allowed to replace the one reported: the
 * position is given as `[<unprintable>]` then, and the failure of the segment is dropped.
 * Anything else (KeyboardInterrupt and the like) is not ours to swallow, it replaces the
 * failure reported. Always leaves an error set.
 */
static PyObject *
report_taken(ModuleState *state, PyObject *exc, PyObject *segment)
{
    if (segment == NULL) {
        if (!PyErr_ExceptionMatches(PyExc_Exception)) {
            Py_DECREF(exc);
            return NULL;
        }
        PyErr_Clear();
        segment = PyUnicode_FromString("[<unprintable>]");
        if (segment == NULL) {
            Py_DECREF(exc);
            return NULL;
        }
    }
    PyObject *r = PyObject_CallFunctionObjArgs(state->report, segment, exc, NULL);
    Py_DECREF(segment);
    if (r != NULL) {  /* report is documented to raise - make sure nothing is swallowed */
        Py_DECREF(r);
        PyErr_SetRaisedException(exc);
        return NULL;
    }
    Py_DECREF(exc);
    return NULL;
}

/* the error set taken to be reported - NULL, with it left set, when it is not ours to wrap */
static inline PyObject *
take_to_report(void)
{
    if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
    return PyErr_GetRaisedException();
}

static PyObject *
report_at_index(ModuleState *state, Py_ssize_t index)
{
    PyObject *exc = take_to_report();
    if (exc == NULL) return NULL;
    return report_taken(state, exc, PyUnicode_FromFormat("[%zd]", index));
}

static PyObject *
report_at_key(ModuleState *state, PyObject *key, int quoted)
{
    PyObject *exc = take_to_report();
    if (exc == NULL) return NULL;
    return report_taken(state, exc, PyUnicode_FromFormat(quoted ? "[\"%S\"]" : "[%S]", key));
}

/* ---------------------------------------------------------- checks */

/*
 * What a validation is asked for besides the spec and the value. A key of a mapping is read
 * from the text json spells it as: `int`, `float`, `bool`, `None`, a literal and an enum
 * accept the spelling `basic_key` writes them as - which no other value is accepted as. The
 * flag is kept for the alternatives of a union, the target of an alias and what a validator
 * gives, and dropped for everything nested in a container.
 */
enum {
    VALIDATE_IGNORE_EXTRA = 1,
    VALIDATE_AS_KEY = 2,
};

static int spec_check(ModuleState *state, Spec *spec, PyObject *value);
static PyObject *validate_spec(ModuleState *state, Spec *spec, PyObject *value, int flags);
typedef struct MissingWalk MissingWalk;
/* how a spec is told to accept `Missing`: through its validators and verifiers (a spec nested in
 * an annotation), as the outermost spec of an annotation, whose own validators and verifiers
 * never see `Missing`, as that one when it holds some - then only an explicit `Missing` accepts it -
 * or as an alternative of a union within it, which accepts it the same way and holds no
 * validators or verifiers of its own */
enum { MISSING_CHECKED = 0, MISSING_OUTERMOST = 1, MISSING_UNCHECKED = 2, MISSING_ALTERNATIVE = 3 };

static int spec_accepts_missing(ModuleState *state, Spec *spec, MissingWalk *outer, int mode);
static PyObject *undeclared_key(Spec *spec, PyObject *entries);

static inline int
is_text_like(PyObject *value)
{
    return PyUnicode_Check(value) || PyBytes_Check(value) || PyByteArray_Check(value) || PyMemoryView_Check(value);
}

/*
 * The int a float is read as - json writes a whole number as a float at times, up to the
 * last one a float holds without gaps. A new reference, NULL without an error for a float
 * which is no such number, NULL with an error when making the int failed.
 */
static PyObject *
whole_float_as_int(PyObject *value)
{
    double number = PyFloat_AsDouble(value);
    if (number == -1.0 && PyErr_Occurred()) return NULL;
    if (isfinite(number) && floor(number) == number && fabs(number) <= 9007199254740992.0) {
        return PyLong_FromDouble(number);
    }
    return NULL;
}

/*
 * What a literal accepts for a value - 1 with it in `accepted`, a new reference, 0 for
 * nothing, -1 with an error set. Being equal is not enough, as `True == 1 == 1.0` while
 * neither is the other: a value matches a literal of its very type, and is accepted as it
 * is. A str or an int also matches a literal it is equal to when one of the two is the
 * plain type and the other a subclass of it - the value json carries of an enum member,
 * or an enum member given for the plain value it carries - and the literal is what is
 * accepted then, so the attribute holds one of its literals either way. A float which is a whole number
 * matches the literal of that int the same way - never one of a bool.
 */
static int
literal_match(PyObject *literals, PyObject *value, PyObject **accepted)
{
    PyObject *spelled_as = NULL;  /* the first literal of the other spelling the value is equal to */
    for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(literals); i++) {
        PyObject *literal = PyTuple_GET_ITEM(literals, i);
        int same = Py_TYPE(literal) == Py_TYPE(value);
        int spelled = !same && spelled_as == NULL
            && ((PyUnicode_Check(value) && PyUnicode_Check(literal)
                 && (PyUnicode_CheckExact(value) || PyUnicode_CheckExact(literal)))
                || (PyLong_Check(value) && PyLong_Check(literal) && !PyBool_Check(value) && !PyBool_Check(literal)
                    && (PyLong_CheckExact(value) || PyLong_CheckExact(literal))));
        if (!same && !spelled) continue;
        int equal = literal == value ? 1 : PyObject_RichCompareBool(literal, value, Py_EQ);
        if (equal < 0) return -1;
        if (!equal) continue;
        if (same) {  /* a literal of the very type wins, whatever the order of the literals */
            *accepted = Py_NewRef(value);
            return 1;
        }
        spelled_as = literal;
    }
    if (spelled_as == NULL) {
        if (!PyFloat_Check(value)) return 0;
        PyObject *number = whole_float_as_int(value);
        if (number == NULL) return PyErr_Occurred() ? -1 : 0;
        int r = literal_match(literals, number, accepted);
        Py_DECREF(number);
        return r;
    }
    *accepted = Py_NewRef(spelled_as);
    return 1;
}

/* the target of an alias, compiled on its first use - NULL with an error set on failure */
static Spec *
alias_target(ModuleState *state, Spec *spec)
{
    /* one referring back to an alias it is within has the target of that - which is compiled
     * before anything within it can be validated */
    if (spec->linked != NULL) return alias_target(state, spec->linked);
    /* published once and never replaced - read and published within a critical section
     * of the alias, which a build with the GIL compiles to nothing, so a target seen here
     * is seen whole */
    Spec *target;
    Py_BEGIN_CRITICAL_SECTION(spec->annotation);
    target = spec->children[0];
    Py_END_CRITICAL_SECTION();
    if (target != NULL) return target;
    /* compiled outside of it - describing runs Python, which may validate the very same
     * alias again, a recursive one */
    PyObject *description = PyObject_CallOneArg(state->describe, spec->annotation);
    if (description == NULL) return NULL;
    Spec *compiled = spec_compile(state, description, spec);
    Py_DECREF(description);
    if (compiled == NULL) return NULL;
    Spec *published;
    Py_BEGIN_CRITICAL_SECTION(spec->annotation);
    published = spec->children[0];
    if (published == NULL) spec->children[0] = compiled;
    Py_END_CRITICAL_SECTION();
    if (published == NULL) return compiled;
    spec_free(compiled);  /* another thread was first, `published` holds its target */
    return published;
}

/* a snapshot made here, kept from the collector before any code of the user runs: nothing
 * else holds it then, and nothing can find it until `finish_elements` hands it over - so it
 * can be changed in place, its hash never computed. Changed only after code of the user ran
 * for the elements before, it could have been found, hashed and let go of again, which no
 * count of its references tells */
static inline PyObject *
private_snapshot(PyObject *snapshot)
{
    if (snapshot != NULL) PyObject_GC_UnTrack(snapshot);
    return snapshot;
}

/* the elements of a value as a tuple, for what is accepted as a sequence: the tuple itself,
 * a snapshot of a list, NULL without an error for anything else - with an error for a
 * sequence which fails to iterate. A snapshot is `owned`, see `private_snapshot` */
static PyObject *
sequence_snapshot(ModuleState *state, PyObject *value, int *owned)
{
    if (PyTuple_CheckExact(value)) {
        *owned = 0;
        return Py_NewRef(value);
    }
    *owned = 1;
    if (PyList_CheckExact(value)) return private_snapshot(PyList_AsTuple(value));
    int r = PyObject_IsInstance(value, state->sequence);
    if (r <= 0) return NULL;
    return private_snapshot(PySequence_Tuple(value));
}

/* the elements of a value as a tuple, for what is accepted as a set: a snapshot of a set,
 * or what is accepted as a sequence - NULL without an error for anything else, the mappings
 * and the views of them, the generators and the iterators among it */
/* the elements of a set as a tuple - without the GIL, iterating a set another thread
 * changes fails, so a set which can change is copied first, which is done under its lock */
static PyObject *
set_elements(PyObject *value)
{
#ifdef Py_GIL_DISABLED
    if (!PyFrozenSet_CheckExact(value)) {
        PyObject *frozen = PyFrozenSet_New(value);
        if (frozen == NULL) return NULL;
        PyObject *items = PySequence_Tuple(frozen);
        Py_DECREF(frozen);
        return items;
    }
#endif
    return PySequence_Tuple(value);
}

static PyObject *
set_snapshot(ModuleState *state, PyObject *value, int *owned)
{
    if (PyAnySet_Check(value)) {
        *owned = 1;
        return private_snapshot(set_elements(value));
    }
    return sequence_snapshot(state, value, owned);
}

/*
 * The entries of a mapping as a dictionary to walk - NULL without an error for what is not
 * one. Read the way `validate_mapping` reads it, through its keys and its items rather than
 * through what `items()` hands over, which a mapping of the user could spell as anything:
 * a private copy of a dictionary, a frozendict as it is, any other mapping copied.
 */
static PyObject *
mapping_snapshot(ModuleState *state, PyObject *value)
{
    if (PyDict_Check(value)) return PyDict_Copy(value);
    if (PyFrozenDict_Check(value)) return Py_NewRef(value);
    int r = PyObject_IsInstance(value, state->mapping);
    if (r <= 0) return NULL;
    PyObject *copy = PyDict_New();
    if (copy != NULL && PyDict_Update(copy, value) < 0) Py_CLEAR(copy);
    return copy;
}

/* the spec of the element at an index of an open tuple of `n` elements - the ones leading
 * by position, the ones trailing by position from the end, any other the repeated one */
static inline Spec *
open_tuple_element(Spec *spec, Py_ssize_t index, Py_ssize_t n)
{
    Py_ssize_t trailing = spec->count - spec->leading - 1;
    if (index < spec->leading) return spec->children[index];
    if (index >= n - trailing) return spec->children[spec->leading + 1 + index - (n - trailing)];
    return spec->children[spec->leading];
}

/* whether a callable accepts the calls the annotation of a function describes */
static int
function_accepts(ModuleState *state, Spec *spec, PyObject *value)
{
    if (spec->signature == NULL) return 1;
    return signature_accepts(state, spec->signature, value);
}

/* -------------------------------------------------------- validation */

enum {
    ELEMENTS_SAME,       /* one spec for every element */
    ELEMENTS_POSITIONAL, /* one spec for each position */
    ELEMENTS_OPEN,       /* see `open_tuple_element` */
};

/* the spec of the element at an index of a tuple of `n` elements, as the `layout` tells */
static inline Spec *
element_spec(Spec *spec, int layout, Py_ssize_t index, Py_ssize_t n)
{
    return layout == ELEMENTS_POSITIONAL ? spec->children[index]
        : layout == ELEMENTS_OPEN        ? open_tuple_element(spec, index, n)
                                         : spec->children[0];
}

/*
 * What the element at an index of a tuple validated to (`checked`, which is taken over) set
 * into the `result` of validating the elements: none is made while no element changes, a new
 * tuple is made with the first one which does - or, when the tuple is `owned`, see
 * `private_snapshot`, the tuple is changed in place. The result is kept from the collector
 * until it is whole, see `untracked_tuple` - `finish_elements` hands it over. 0, or -1 with
 * an error set.
 * Inlined: validating every element of a long sequence of plain values passes through it.
 */
static inline Py_ALWAYS_INLINE int
store_element(PyObject *tuple, int owned, PyObject **result, Py_ssize_t index, PyObject *checked)
{
    if (checked == PyTuple_GET_ITEM(tuple, index)) {
        if (*result != NULL && *result != tuple) PyTuple_SET_ITEM(*result, index, checked);
        else Py_DECREF(checked);
        return 0;
    }
    if (*result == NULL) {
        if (owned) {
            *result = tuple;
        } else {
            *result = untracked_tuple(PyTuple_GET_SIZE(tuple));
            if (*result == NULL) {
                Py_DECREF(checked);
                return -1;
            }
            for (Py_ssize_t j = 0; j < index; j++) PyTuple_SET_ITEM(*result, j, Py_NewRef(PyTuple_GET_ITEM(tuple, j)));
        }
    }
    if (*result == tuple) {
        PyObject *previous = PyTuple_GET_ITEM(tuple, index);
        PyTuple_SET_ITEM(tuple, index, checked);
        Py_DECREF(previous);
    } else {
        PyTuple_SET_ITEM(*result, index, checked);
    }
    return 0;
}

/* the elements of a tuple validated, as `store_element` left them - a new reference, handed
 * over to the collector when made here: changed or not, an `owned` tuple is untracked until
 * now, any other is returned as it came */
static inline PyObject *
finish_elements(PyObject *tuple, int owned, PyObject *result)
{
    if (result == NULL) {
        if (owned) track_whole(tuple);
        return Py_NewRef(tuple);
    }
    track_whole(result);
    return result == tuple ? Py_NewRef(tuple) : result;
}

/*
 * The elements of a tuple validated with a spec each - the one of the sequence, the one
 * of the position, or the one an open tuple has for it, as the `layout` tells. The result is a new reference: the tuple itself
 * when no element changes, a new tuple otherwise - or, when the tuple is `owned`, see
 * `private_snapshot`, the tuple changed in place.
 */
static PyObject *
validate_elements(ModuleState *state, Spec *spec, int layout, PyObject *tuple, int owned, int ignore_extra)
{
    Py_ssize_t n = PyTuple_GET_SIZE(tuple);
    PyObject *result = NULL;
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *checked = validate_spec(state, element_spec(spec, layout, i, n), PyTuple_GET_ITEM(tuple, i), ignore_extra);
        if (checked == NULL) {
            if (result != NULL && result != tuple) Py_DECREF(result);
            return report_at_index(state, i);
        }
        if (store_element(tuple, owned, &result, i, checked) < 0) return NULL;
    }
    return finish_elements(tuple, owned, result);
}

/* a conversion of a str by a callable of the standard library, with the error it has */
static PyObject *
converted_str(PyObject *converter, PyObject *value, const char *failure)
{
    PyObject *converted = PyObject_CallOneArg(converter, value);
    if (converted != NULL) return converted;
    if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
    return value_error_from(failure);
}

/* the member of an enum by its value, without calling the enum - 0 when there is none */
static int
enum_member(Spec *spec, PyObject *value, PyObject **member)
{
    *member = NULL;
    if (spec->data == NULL) return 0;
    int found = PyDict_GetItemRef(spec->data, value, member);
    if (found < 0 && PyErr_ExceptionMatches(PyExc_TypeError)) {  /* unhashable, the call decides */
        PyErr_Clear();
        return 0;
    }
    return found;
}

/* a value which is no member of an enum - raised from the lookup which failed, which is
 * taken over. The members are spelled by their names when `named`, by their values otherwise */
static PyObject *
enum_error(ModuleState *state, Spec *spec, PyObject *value, int named, PyObject *cause)
{
    PyObject *allowed = PyObject_CallFunction(state->enum_values, "Oi", spec->base, named);
    PyObject *name = allowed == NULL ? NULL : PyObject_GetAttrString(spec->base, "__name__");
    PyObject *reported = name == NULL ? NULL : reported_type(value);
    if (reported != NULL) {
        PyErr_Format(PyExc_ValueError, "'%U' is not matching any of expected %U %s [%U]", reported, name,
                     named ? "members" : "values", allowed);
        PyObject *exc = PyErr_GetRaisedException();
        PyException_SetCause(exc, Py_NewRef(cause));
        PyErr_SetRaisedException(exc);
    }
    Py_XDECREF(reported);
    Py_XDECREF(name);
    Py_XDECREF(allowed);
    Py_DECREF(cause);
    return NULL;
}

static PyObject *
validate_enum_str(ModuleState *state, Spec *spec, PyObject *value)
{
    PyObject *member;
    int found = enum_member(spec, value, &member);
    if (found < 0) return NULL;
    if (found) return member;
    PyObject *converted = PyObject_CallOneArg(spec->base, value);
    if (converted != NULL) return converted;
    if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
    PyErr_Clear();
    converted = PyObject_GetItem(spec->base, value);  /* the name of a member */
    if (converted != NULL) return converted;
    if (!PyErr_ExceptionMatches(PyExc_KeyError)) return NULL;
    return enum_error(state, spec, value, 0, PyErr_GetRaisedException());
}

static PyObject *validate_key_integer(PyObject *value);

/* a member of an enum of ints - by its value when given an int, by its name when given a
 * str, and by the number a key spells its value as when `as_key`. A bool is no int here -
 * `True` would find the member of 1 */
static PyObject *
validate_enum_int(ModuleState *state, Spec *spec, PyObject *value, int as_key)
{
    if (PyLong_Check(value)) {
        PyObject *member;
        int found = enum_member(spec, value, &member);
        if (found < 0) return NULL;
        if (found) return member;
        PyObject *converted = PyObject_CallOneArg(spec->base, value);
        if (converted != NULL) return converted;
        if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
        return enum_error(state, spec, value, 0, PyErr_GetRaisedException());
    }
    /* a str - for a key the number of a member, which is its value, then the name of one */
    if (as_key) {
        PyObject *number = validate_key_integer(value);
        if (number != NULL) {
            PyObject *member = validate_enum_int(state, spec, number, 0);
            Py_DECREF(number);
            if (member != NULL) return member;
        }
        if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
        PyErr_Clear();
    }
    PyObject *converted = PyObject_GetItem(spec->base, value);
    if (converted != NULL) return converted;
    if (!PyErr_ExceptionMatches(PyExc_KeyError)) return NULL;
    return enum_error(state, spec, value, 1, PyErr_GetRaisedException());
}

static PyObject *struct_validate_value(ModuleState *state, PyObject *cls, PyObject *value, int ignore_extra);

/* the entries of a dictionary before a key, copied into another */
static int
copy_entries_before(PyObject *source, PyObject *key, PyObject *target)
{
    PyObject *k;
    PyObject *v;
    Py_ssize_t position = 0;
    while (PyDict_Next(source, &position, &k, &v)) {
        if (k == key) return 0;
        if (PyDict_SetItem(target, k, v) < 0) return -1;
    }
    return 0;
}

/*
 * A dictionary is validated through a private copy, which is the result when no key
 * converts - nothing here reads what another thread could be changing, and a value of
 * an existing key is set while iterating, which keeps the keys. A frozendict can't
 * change, so it is read as it is, and a Map holding nothing which converts is the result
 * already. Any other mapping is copied into a dictionary first.
 */
static PyObject *
validate_mapping(ModuleState *state, Spec *spec, PyObject *value, int ignore_extra)
{
    PyObject *source;  /* what is iterated */
    int owned;         /* whether the source is private, and so the result to be */
    if (PyDict_Check(value)) {
        source = PyDict_Copy(value);
        owned = 1;
    } else if (PyFrozenDict_Check(value)) {
        source = Py_NewRef(value);
        owned = 0;
    } else {
        int r = PyObject_IsInstance(value, state->mapping);
        if (r < 0) return NULL;
        if (!r) return type_error("Mapping", value);
        source = PyDict_New();
        if (source != NULL && PyDict_Update(source, value) < 0) Py_CLEAR(source);
        owned = 1;
    }
    if (source == NULL) return NULL;

    PyObject *result = owned ? Py_NewRef(source) : NULL;  /* made when a value converts */
    PyObject *rekeyed = NULL;  /* made when a key converts, which changes the layout */
    PyObject *key;
    PyObject *item;
    Py_ssize_t position = 0;
    while (PyDict_Next(source, &position, &key, &item)) {
        PyObject *checked_key = validate_spec(state, spec->children[0], key, ignore_extra | VALIDATE_AS_KEY);
        PyObject *checked_item = checked_key == NULL ? NULL : validate_spec(state, spec->children[1], item, ignore_extra);
        if (checked_item == NULL) {
            report_at_key(state, key, 0);
            Py_XDECREF(checked_key);
            goto fail;
        }
        int failed = 0;
        if (checked_key != key || rekeyed != NULL) {
            if (rekeyed == NULL) {
                rekeyed = PyDict_New();
                failed = rekeyed == NULL || copy_entries_before(result != NULL ? result : source, key, rekeyed) < 0;
            }
            if (!failed) {
                /* two keys converted to one - the second would silently replace the first */
                int present = PyDict_Contains(rekeyed, checked_key);
                if (present > 0) {
                    PyErr_Format(PyExc_ValueError, "Key converts to '%S', which another key converted to already", checked_key);
                    Py_DECREF(checked_key);
                    Py_DECREF(checked_item);
                    report_at_key(state, key, 0);
                    goto fail;
                }
                failed = present < 0 || PyDict_SetItem(rekeyed, checked_key, checked_item) < 0;
            }
        } else if (checked_item != item) {
            if (result == NULL) {
                result = PyDict_New();
                failed = result == NULL || copy_entries_before(source, key, result) < 0;
            }
            if (!failed) failed = PyDict_SetItem(result, key, checked_item) < 0;
        } else if (result != NULL && result != source) {
            failed = PyDict_SetItem(result, key, item) < 0;
        }
        Py_DECREF(checked_key);
        Py_DECREF(checked_item);
        if (failed) goto fail;
    }

    PyObject *validated = rekeyed != NULL ? rekeyed : result;
    if (rekeyed != NULL) Py_XDECREF(result);
    Py_DECREF(source);
    if (validated == NULL) {
        /* a frozendict holding nothing which converts - the Map it is, or the Map of it */
        if (PyObject_TypeCheck(value, (PyTypeObject *)state->map)) return Py_NewRef(value);
        return PyObject_CallOneArg(state->map, value);
    }
    PyObject *mapped = PyObject_CallOneArg(state->map, validated);
    Py_DECREF(validated);
    return mapped;

fail:
    Py_XDECREF(rekeyed);
    Py_XDECREF(result);
    Py_DECREF(source);
    return NULL;
}

/* the first key of a dictionary which the TypedDict does not declare, a new reference - NULL
 * without an error when there is none */
static PyObject *
undeclared_key(Spec *spec, PyObject *entries)
{
    PyObject *key;
    PyObject *item;
    Py_ssize_t position = 0;
    while (PyDict_Next(entries, &position, &key, &item)) {
        int declared = 0;
        for (Py_ssize_t i = 0; !declared && i < spec->count; i++) {
            declared = PyObject_RichCompareBool(key, PyTuple_GET_ITEM(PyTuple_GET_ITEM(spec->data, i), 0), Py_EQ);
            if (declared < 0) return NULL;
        }
        if (!declared) return Py_NewRef(key);
    }
    return NULL;
}

/* whether a mapping is accepted as the TypedDict as it is - a key which is not declared is
 * refused, as validating refuses it, and so is a key given with a value which is not accepted
 * as it is, whether it is required or not. Not inlined into the walk, see `elements_as_is` */
static Py_NO_INLINE int
typed_dict_check(ModuleState *state, Spec *spec, PyObject *value)
{
    if (!PyAnyDict_Check(value)) {
        int r = PyObject_IsInstance(value, state->mapping);
        if (r <= 0) return r;
    }
    PyObject *entries = mapping_snapshot(state, value);  /* read from, as validating reads it */
    if (entries == NULL) return PyErr_Occurred() ? -1 : 0;
    PyObject *unknown = undeclared_key(spec, entries);
    int accepted = unknown != NULL ? 0 : PyErr_Occurred() ? -1 : 1;
    Py_XDECREF(unknown);
    for (Py_ssize_t i = 0; accepted > 0 && i < spec->count; i++) {
        PyObject *entry = PyTuple_GET_ITEM(spec->data, i);
        PyObject *item;
        int present = PyMapping_GetOptionalItem(entries, PyTuple_GET_ITEM(entry, 0), &item);
        if (present > 0) {
            accepted = spec_check(state, spec->children[i], item);
            Py_DECREF(item);
        } else {
            accepted = present < 0 ? -1 : PyTuple_GET_ITEM(entry, 1) != Py_True;
        }
    }
    Py_DECREF(entries);
    return accepted;
}

/*
 * A TypedDict refuses a key it does not declare, before any of the values is validated,
 * the way a State does - or leaves it out when `ignore_extra`.
 */
static PyObject *
validate_typed_dict(ModuleState *state, Spec *spec, PyObject *value, int ignore_extra)
{
    if (!PyAnyDict_Check(value)) {
        int r = PyObject_IsInstance(value, state->mapping);
        if (r < 0) return NULL;
        if (!r) return type_error_of(spec->base, value);
    }
    /* what the declared keys are read from - a snapshot, which the code validating the
     * values can't change, whether the undeclared keys are refused or not */
    PyObject *source = mapping_snapshot(state, value);
    if (source == NULL) return PyErr_Occurred() ? NULL : type_error_of(spec->base, value);
    if (!ignore_extra) {
        PyObject *unknown = undeclared_key(spec, source);
        if (unknown != NULL) {
            PyErr_Format(PyExc_TypeError, "Unexpected key '%S' for %s", unknown,
                         PyType_Check(spec->base) ? ((PyTypeObject *)spec->base)->tp_name : "TypedDict");
            Py_DECREF(unknown);
            Py_DECREF(source);
            return NULL;
        }
        if (PyErr_Occurred()) {
            Py_DECREF(source);
            return NULL;
        }
    }
    PyObject *result = PyDict_New();
    if (result == NULL) {
        Py_DECREF(source);
        return NULL;
    }
    for (Py_ssize_t i = 0; i < spec->count; i++) {
        PyObject *entry = PyTuple_GET_ITEM(spec->data, i);
        PyObject *key = PyTuple_GET_ITEM(entry, 0);
        PyObject *item = NULL;
        int present = PyMapping_GetOptionalItem(source, key, &item);
        if (present < 0) goto fail;
        if (!present) {
            if (PyTuple_GET_ITEM(entry, 1) == Py_True) {
                PyErr_Format(PyExc_KeyError, "Value for '%U' is required", key);
                report_at_key(state, key, 1);
                goto fail;
            }
            continue;  /* an optional key which was not provided */
        }
        PyObject *checked = validate_spec(state, spec->children[i], item, ignore_extra);
        Py_DECREF(item);
        if (checked == NULL) {
            report_at_key(state, key, 1);
            goto fail;
        }
        int failed = PyDict_SetItem(result, key, checked) < 0;
        Py_DECREF(checked);
        if (failed) goto fail;
    }
    PyObject *mapped = PyObject_CallOneArg(state->map, result);
    Py_DECREF(result);
    Py_DECREF(source);
    return mapped;
fail:
    Py_DECREF(result);
    Py_DECREF(source);
    return NULL;
}

/* whether the error set is an alternative of a union refusing the value - one running out of
 * depth or memory refused nothing, and the next one is not to be tried in its place */
static inline int
alternative_refused(void)
{
    return PyErr_ExceptionMatches(PyExc_Exception) && !PyErr_ExceptionMatches(PyExc_RecursionError)
        && !PyErr_ExceptionMatches(PyExc_MemoryError);
}

/* the error set, taken over into the list of what the alternatives of a union failed with -
 * which is made for the first of them */
static int
gather_error(PyObject **errors)
{
    PyObject *exc = PyErr_GetRaisedException();
    if (*errors == NULL) *errors = PyList_New(0);
    int failed = *errors == NULL || PyList_Append(*errors, exc) < 0;
    Py_DECREF(exc);
    return failed ? -1 : 0;
}

/*
 * Whether a value is accepted as it is - what `spec_check` tells and the first pass of a union
 * decides by - and, where the whole of it is, the value validated, made in the same walk.
 * Checking and then validating would walk the value twice, and a union nested in it would check
 * what is within it again, as would every union nested in that - a document would take time
 * growing with the square of how deep it goes. That holds for a value accepted as it is and made
 * whole here; one which is only checked (below) or refused, and so validated or converted after,
 * is still walked again by every union nested in it.
 *
 * Made is only what validating runs no code of the user for: a spec with a validator or a
 * verifier, a class (a State among them), a function, a set, a TypedDict, a container which is
 * no list, tuple, dict, frozendict or Map, and a mapping with a key which is no str or int, are
 * checked only - and the rest of the walk checks only too, the value being validated once it is
 * told accepted, as it always was. So nothing of the user runs while the walk makes anything, and
 * what does runs as often, and in the same order, as when every value was checked first.
 *
 * `built` is where what is made goes - NULL to check only, which is how the walk goes on below
 * anything checked only.
 */
typedef enum {  /* told apart the way the result of `spec_check` is: below zero, zero, above it */
    AS_IS_FAILED = -1,  /* an error set - what the check fails with */
    AS_IS_REFUSED = 0,  /* not accepted as it is */
    AS_IS_BUILT = 1,    /* accepted as it is, and validated - handed over */
    AS_IS_CHECKED = 2,  /* accepted as it is, to be validated */
} AsIs;

/* the walk compiled twice, see `walk_as_is` */
static Py_NO_INLINE AsIs check_as_is(ModuleState *state, Spec *spec, PyObject *value);
static Py_NO_INLINE AsIs build_as_is(ModuleState *state, Spec *spec, PyObject *value, PyObject **built);

static inline AsIs
validate_as_is(ModuleState *state, Spec *spec, PyObject *value, PyObject **built)
{
    return built == NULL ? check_as_is(state, spec, value) : build_as_is(state, spec, value, built);
}

/* the elements of what is accepted as a tuple, a sequence or a set, see `validate_elements` -
 * guarded against recursion here, where the walk recurses, and not inlined, nor is
 * `mapping_as_is`: what they keep would weigh on the frame of every step of the walk */
static Py_NO_INLINE AsIs
elements_as_is(ModuleState *state, Spec *spec, PyObject *value, PyObject **built)
{
    if (Py_EnterRecursiveCall(" while checking a value")) return AS_IS_FAILED;
    int owned = 0;  /* a set is only checked here, see `built` below */
    PyObject *tuple = spec->kind == SPEC_SET ? set_elements(value) : sequence_snapshot(state, value, &owned);
    if (tuple == NULL) {
        Py_LeaveRecursiveCall();
        return PyErr_Occurred() ? AS_IS_FAILED : AS_IS_REFUSED;
    }
    if (!PyTuple_CheckExact(value) && !PyList_CheckExact(value)) built = NULL;
    int layout = spec->kind == SPEC_TUPLE ? ELEMENTS_POSITIONAL : spec->kind == SPEC_OPEN_TUPLE ? ELEMENTS_OPEN : ELEMENTS_SAME;
    Py_ssize_t n = PyTuple_GET_SIZE(tuple);
    AsIs outcome = built != NULL ? AS_IS_BUILT : AS_IS_CHECKED;
    if (layout == ELEMENTS_POSITIONAL ? n != spec->count : layout == ELEMENTS_OPEN && n < spec->count - 1) {
        outcome = AS_IS_REFUSED;
    }
    PyObject *result = NULL;
    /* made while every element is, then only checked from the first which is not - each in a loop
     * of its own, which keeps checking each element of a long one short */
    Py_ssize_t i = 0;
    for (; outcome == AS_IS_BUILT && i < n; i++) {
        PyObject *checked;
        outcome = validate_as_is(state, element_spec(spec, layout, i, n), PyTuple_GET_ITEM(tuple, i), &checked);
        if (outcome == AS_IS_BUILT && store_element(tuple, owned, &result, i, checked) < 0) outcome = AS_IS_FAILED;
    }
    if (layout == ELEMENTS_SAME) {
        Spec *element = spec->children[0];  /* read once - read for each element, it costs about as much as checking an int */
        for (; outcome == AS_IS_CHECKED && i < n; i++) outcome = validate_as_is(state, element, PyTuple_GET_ITEM(tuple, i), NULL);
    } else {
        for (; outcome == AS_IS_CHECKED && i < n; i++) {
            outcome = validate_as_is(state, element_spec(spec, layout, i, n), PyTuple_GET_ITEM(tuple, i), NULL);
        }
    }
    if (outcome == AS_IS_BUILT) *built = finish_elements(tuple, owned, result);
    else if (result != NULL && result != tuple) Py_DECREF(result);
    Py_DECREF(tuple);
    Py_LeaveRecursiveCall();
    return outcome;
}

/* the entries of what is accepted as a mapping, see `validate_mapping` - made only for a dict, a
 * frozendict or a Map with every key a str or an int: setting an entry, or making the Map, hashes
 * and compares keys, which runs code of the user for any other, and would run it again when what
 * is made here is left for the validation after. A str or an int accepted as it is validates to
 * itself, so a key is only checked */
static Py_NO_INLINE AsIs
mapping_as_is(ModuleState *state, Spec *spec, PyObject *value, PyObject **built)
{
    if (Py_EnterRecursiveCall(" while checking a value")) return AS_IS_FAILED;
    PyObject *source = mapping_snapshot(state, value);
    if (source == NULL) {
        Py_LeaveRecursiveCall();
        return PyErr_Occurred() ? AS_IS_FAILED : AS_IS_REFUSED;
    }
    if (!PyDict_CheckExact(value) && !PyFrozenDict_CheckExact(value) && !Py_IS_TYPE(value, (PyTypeObject *)state->map)) {
        built = NULL;
    }
    PyObject *key;
    PyObject *item;
    Py_ssize_t position = 0;
    while (built != NULL && PyDict_Next(source, &position, &key, NULL)) {
        if (!PyUnicode_CheckExact(key) && !PyLong_CheckExact(key)) built = NULL;
    }
    PyObject *result = source != value ? Py_NewRef(source) : NULL;  /* a private copy, or made when a value changes */
    AsIs outcome = built != NULL ? AS_IS_BUILT : AS_IS_CHECKED;
    position = 0;
    /* made while every entry is, then only checked from the first which is not, see `elements_as_is` */
    while (outcome == AS_IS_BUILT && PyDict_Next(source, &position, &key, &item)) {
        AsIs accepted = validate_as_is(state, spec->children[0], key, NULL);
        if (accepted <= AS_IS_REFUSED) {
            outcome = accepted;
            continue;
        }
        PyObject *checked;
        outcome = validate_as_is(state, spec->children[1], item, &checked);
        if (outcome != AS_IS_BUILT) continue;
        if (checked == item) {
            Py_DECREF(checked);
            continue;
        }
        if (result == NULL) {  /* a copy of what can't change, set while iterating it, which keeps the keys */
            result = PyDict_New();
            if (result != NULL && PyDict_Update(result, source) < 0) Py_CLEAR(result);
        }
        if (result == NULL || PyDict_SetItem(result, key, checked) < 0) outcome = AS_IS_FAILED;
        Py_DECREF(checked);
    }
    while (outcome == AS_IS_CHECKED && PyDict_Next(source, &position, &key, &item)) {
        outcome = validate_as_is(state, spec->children[0], key, NULL);
        if (outcome == AS_IS_CHECKED) outcome = validate_as_is(state, spec->children[1], item, NULL);
    }
    if (outcome == AS_IS_BUILT) {
        if (result != NULL) *built = PyObject_CallOneArg(state->map, result);
        else if (PyObject_TypeCheck(value, (PyTypeObject *)state->map)) *built = Py_NewRef(value);
        else *built = PyObject_CallOneArg(state->map, value);
        if (*built == NULL) outcome = AS_IS_FAILED;
    }
    Py_XDECREF(result);
    Py_DECREF(source);
    Py_LeaveRecursiveCall();
    return outcome;
}

/*
 * The walk - compiled twice, inlined into each: checking only (`check_as_is`), where every test
 * of `built` folds away, which keeps checking each element of a long container as short as it
 * was when checking was a walk of its own, and making what is accepted (`build_as_is`).
 *
 * A value nested deeply goes through a few steps of it for each level, so how many frames those
 * take, and how large, is how deep it can go on the stack of a thread: an alias is followed in
 * the frame which met it, a container is handed in tail position to what walks its elements,
 * which guards the recursion, and so is a TypedDict - a level takes the frame of the container
 * and, where it is an alternative, of the union.
 */
static inline Py_ALWAYS_INLINE AsIs
walk_as_is(ModuleState *state, Spec *spec, PyObject *value, PyObject **built)
{
    int r;  /* for a value which is what it validates to when accepted, see below */
walk:
    if (spec->validating != NULL || spec->verifying != NULL) built = NULL;
    switch (spec->kind) {
    case SPEC_ANY:
        r = 1;
        break;
    case SPEC_NONE:
        r = value == Py_None;
        break;
    case SPEC_MISSING:
        r = value == state->missing;
        break;
    case SPEC_LITERAL: {
        PyObject *accepted;
        r = literal_match(spec->data, value, &accepted);
        if (r > 0) {
            Py_DECREF(accepted);
            r = accepted == value;
        }
        break;
    }
    case SPEC_BOOL:
        r = PyBool_Check(value);
        break;
    case SPEC_INT:
        r = PyLong_Check(value) && !PyBool_Check(value);  /* a bool is an int to the language, not to the annotation */
        break;
    case SPEC_FLOAT:
        r = PyFloat_Check(value);
        break;
    case SPEC_STR:
        r = PyUnicode_Check(value);
        break;
    case SPEC_BYTES:
        r = PyBytes_Check(value);
        break;
    case SPEC_UUID:
        r = PyObject_IsInstance(value, state->uuid);
        break;
    case SPEC_DATETIME:
        r = PyObject_IsInstance(value, state->datetime);
        break;
    case SPEC_DATE:
        /* a datetime is a date for the language, and none for the annotation */
        r = PyObject_IsInstance(value, state->datetime);
        if (r == 0) r = PyObject_IsInstance(value, state->date);
        else if (r > 0) r = 0;
        break;
    case SPEC_TIME:
        r = PyObject_IsInstance(value, state->time);
        break;
    case SPEC_TIMEDELTA:
        r = PyObject_IsInstance(value, state->timedelta);
        break;
    case SPEC_PATH:
        r = PyObject_IsInstance(value, state->path);
        break;
    case SPEC_STR_ENUM:
    case SPEC_INT_ENUM:
        r = PyObject_IsInstance(value, spec->base);
        break;
    case SPEC_META:
        r = PyObject_IsInstance(value, state->meta);
        break;
    /* what the ones below validate to is made by code of the user, or is no value checked here */
    case SPEC_STATE:
    case SPEC_CUSTOM_STATE:
        built = NULL;
        /* a dictionary is never an instance, see struct_validate_value */
        r = Py_IS_TYPE(value, (PyTypeObject *)spec->base) ? 1 : PyAnyDict_Check(value) ? 0 : PyObject_IsInstance(value, spec->base);
        break;
    case SPEC_CUSTOM:
        built = NULL;
        r = PyObject_IsInstance(value, spec->base);
        break;
    case SPEC_FUNCTION:
        built = NULL;
        r = PyCallable_Check(value) ? function_accepts(state, spec, value) : 0;
        break;
    case SPEC_TYPED_DICT:
        built = NULL;
        if (Py_EnterRecursiveCall(" while checking a value")) return AS_IS_FAILED;
        r = typed_dict_check(state, spec, value);
        Py_LeaveRecursiveCall();
        break;
    case SPEC_TUPLE:
    case SPEC_OPEN_TUPLE:
    case SPEC_SEQUENCE:
        return is_text_like(value) ? AS_IS_REFUSED : elements_as_is(state, spec, value, built);
    case SPEC_SET:
        return PyAnySet_Check(value) ? elements_as_is(state, spec, value, built) : AS_IS_REFUSED;
    case SPEC_MAPPING:
        return mapping_as_is(state, spec, value, built);
    case SPEC_UNION: {
        /* the first alternative accepting it */
        if (Py_EnterRecursiveCall(" while checking a value")) return AS_IS_FAILED;
        AsIs outcome = AS_IS_REFUSED;
        for (Py_ssize_t i = 0; outcome == AS_IS_REFUSED && i < spec->count; i++) {
            outcome = validate_as_is(state, spec->children[i], value, built);
        }
        Py_LeaveRecursiveCall();
        return outcome;
    }
    case SPEC_VALIDABLE: {
        if (Py_EnterRecursiveCall(" while checking a value")) return AS_IS_FAILED;
        AsIs outcome = validate_as_is(state, spec->children[0], value, NULL);
        Py_LeaveRecursiveCall();
        return outcome;
    }
    case SPEC_ALIAS: {
        Spec *target = alias_target(state, spec);
        if (target == NULL) return AS_IS_FAILED;
        /* followed in this frame - one referring back to itself through a union or a
         * container recurses through their guard */
        if (target->kind != SPEC_ALIAS) {
            spec = target;
            goto walk;
        }
        /* an alias standing for nothing but an alias - `type A = A` - is followed through
         * the guard, so a cycle of aliases ends in a RecursionError instead of spinning */
        if (Py_EnterRecursiveCall(" while checking a value")) return AS_IS_FAILED;
        AsIs outcome = validate_as_is(state, target, value, built);
        Py_LeaveRecursiveCall();
        return outcome;
    }
    default:
        PyErr_Format(PyExc_TypeError, "unknown spec kind %d", spec->kind);
        return AS_IS_FAILED;
    }
    if (r <= 0) return (AsIs)r;
    if (built == NULL) return AS_IS_CHECKED;
    *built = Py_NewRef(value);
    return AS_IS_BUILT;
}

static Py_NO_INLINE AsIs
check_as_is(ModuleState *state, Spec *spec, PyObject *value)
{
    return walk_as_is(state, spec, value, NULL);
}

static Py_NO_INLINE AsIs
build_as_is(ModuleState *state, Spec *spec, PyObject *value, PyObject **built)
{
    return walk_as_is(state, spec, value, built);
}

/* whether a value is accepted as it is - 1, 0, or -1 with an error set */
static int
spec_check(ModuleState *state, Spec *spec, PyObject *value)
{
    AsIs outcome = validate_as_is(state, spec, value, NULL);
    return outcome == AS_IS_FAILED ? -1 : outcome != AS_IS_REFUSED;
}

/* the alternatives of a union a first pass attempted - as the bits of a word for as many as
 * it holds, which keeps the frame small: a union nested in itself recurses through it once
 * for every level, so its size is how deep a document can go on a small stack */
#define UNION_BITS 64

static PyObject *
validate_union(ModuleState *state, Spec *spec, PyObject *value, int flags)
{
    PyObject *errors = NULL;  /* made with the first one - most values are accepted without any */
    /* each alternative is attempted once - the second pass leaves out what the first one
     * attempted, so the code of the user runs once, and fails into one error, for each */
    uint64_t bits = 0;
    unsigned char *attempted = NULL;  /* only past the bits of a word */
    if (spec->count > UNION_BITS) {
        attempted = PyMem_Calloc((size_t)spec->count, 1);
        if (attempted == NULL) return PyErr_NoMemory();
    }
#define ATTEMPTED(i) (attempted != NULL ? attempted[i] : (int)((bits >> (i)) & 1))
#define ATTEMPT(i) \
    do { \
        if (attempted != NULL) attempted[i] = 1; \
        else bits |= (uint64_t)1 << (i); \
    } while (0)
    /* an alternative the value already matches wins over one which would only convert
     * it - resolving in the declaration order alone would let the `float` of
     * `str | float | int` turn every int into a float. A whole float is read as the int
     * it holds, so after what takes the float as it is comes what takes that int as it
     * is - `bool | int` reads `1.0` as `1`, as it reads `1` */
    PyObject *whole = NULL;  /* made only once no alternative took the float as it is */
    for (int pass = 0; pass < 3; pass++) {
        if (pass == 1) {
            if (!PyFloat_Check(value)) continue;
            whole = whole_float_as_int(value);
            if (whole == NULL) {
                if (PyErr_Occurred()) goto fail_whole;
                continue;
            }
        }
        for (Py_ssize_t i = 0; i < spec->count; i++) {
            Spec *alternative = spec->children[i];
            PyObject *validated = NULL;  /* made already by the first pass, where nothing of the user runs */
            if (pass < 2) {
                if (ATTEMPTED(i)) continue;
                /* the whole float is only checked - it is the float which is validated */
                int r = pass == 0 ? (int)validate_as_is(state, alternative, value, &validated)
                                  : spec_check(state, alternative, whole);
                if (r < 0) {
                    if (!alternative_refused()) goto fail_whole;
                    ATTEMPT(i);  /* refused already - its validation would refuse it too */
                    if (gather_error(&errors) < 0) goto fail_whole;
                    continue;
                }
                if (!r) continue;
                ATTEMPT(i);
            } else if (ATTEMPTED(i)) {
                continue;
            }
            if (validated == NULL) validated = validate_spec(state, alternative, value, flags);
            if (validated != NULL) {
                Py_XDECREF(whole);
                PyMem_Free(attempted);
                Py_XDECREF(errors);
                return validated;
            }
            if (!alternative_refused() || gather_error(&errors) < 0) goto fail_whole;
        }
    }
    Py_XDECREF(whole);
    if (errors == NULL && (errors = PyList_New(0)) == NULL) goto fail;  /* a union of nothing */
    PyObject *names = PyList_New(0);
    if (names == NULL) goto fail;
    for (Py_ssize_t i = 0; i < spec->count; i++) {
        PyObject *name = PyObject_GetAttr(spec->children[i]->annotation, state->str_type_name);
        int failed = name == NULL || PyList_Append(names, name) < 0;
        Py_XDECREF(name);
        if (failed) {
            Py_DECREF(names);
            goto fail;
        }
    }
    PyObject *separator = PyUnicode_FromString(" | ");
    PyObject *joined = separator == NULL ? NULL : PyUnicode_Join(separator, names);
    Py_XDECREF(separator);
    Py_DECREF(names);
    if (joined == NULL) goto fail;
    PyObject *reported = reported_type(value);
    PyObject *message = reported == NULL ? NULL : PyUnicode_FromFormat(
        "'%U' is not matching any of the allowed alternatives: %U", reported, joined);
    Py_XDECREF(reported);
    Py_DECREF(joined);
    if (message == NULL) goto fail;
    PyObject *group = PyObject_CallFunctionObjArgs(state->exception_group, message, errors, NULL);
    Py_DECREF(message);
    if (group != NULL) {
        PyErr_SetRaisedException(group);
    }
    goto fail;
fail_whole:
    Py_XDECREF(whole);
fail:
    PyMem_Free(attempted);
    Py_XDECREF(errors);
    return NULL;
}

#undef ATTEMPTED
#undef ATTEMPT
#undef UNION_BITS

/* whether a str spells the lowercase ASCII word in any case - read off its data, since the
 * `lower` of a subclass is code of the user, whose result is not to be trusted. No character
 * outside of ASCII lowers to an ASCII letter of a word which is compared with here */
static int
equals_ignoring_case(PyObject *text, const char *word)
{
    Py_ssize_t length = (Py_ssize_t)strlen(word);
    if (PyUnicode_GET_LENGTH(text) != length) return 0;
    int kind = PyUnicode_KIND(text);
    const void *data = PyUnicode_DATA(text);
    for (Py_ssize_t i = 0; i < length; i++) {
        Py_UCS4 c = PyUnicode_READ(kind, data, i);
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c != (Py_UCS4)word[i]) return 0;
    }
    return 1;
}

/* whether a str is the ASCII word, in exactly that case */
static int
equals_word(PyObject *text, const char *word)
{
    Py_ssize_t length = (Py_ssize_t)strlen(word);
    if (PyUnicode_GET_LENGTH(text) != length || !PyUnicode_IS_ASCII(text)) return 0;
    return memcmp(PyUnicode_DATA(text), word, (size_t)length) == 0;
}

/*
 * The spellings a key is read from: the ones `basic_key` writes, and no other. The text is
 * checked character by character before anything converts it - the conversions of the
 * language take signs, spaces, underscores and the digits of every script.
 */
static int
is_canonical_integer(const char *text, Py_ssize_t length)
{
    Py_ssize_t i = length > 0 && text[0] == '-' ? 1 : 0;
    if (i >= length) return 0;
    if (text[i] == '0') return length == 1;  /* no leading zero, and no minus zero */
    for (; i < length; i++) {
        if (text[i] < '0' || text[i] > '9') return 0;
    }
    return 1;
}

static Py_ssize_t
skip_digits(const char *text, Py_ssize_t length, Py_ssize_t at)
{
    while (at < length && text[at] >= '0' && text[at] <= '9') at++;
    return at;
}

/* a number as json spells it */
static int
is_json_number(const char *text, Py_ssize_t length)
{
    Py_ssize_t i = length > 0 && text[0] == '-' ? 1 : 0;
    if (i >= length) return 0;
    if (text[i] == '0') {
        i++;
    } else if (text[i] >= '1' && text[i] <= '9') {
        i = skip_digits(text, length, i);
    } else {
        return 0;
    }
    if (i < length && text[i] == '.') {
        Py_ssize_t digits = skip_digits(text, length, i + 1);
        if (digits == i + 1) return 0;
        i = digits;
    }
    if (i < length && (text[i] == 'e' || text[i] == 'E')) {
        i++;
        if (i < length && (text[i] == '+' || text[i] == '-')) i++;
        Py_ssize_t digits = skip_digits(text, length, i);
        if (digits == i) return 0;
        i = digits;
    }
    return i == length;
}

/* the text of an ASCII str, NULL for any other */
static const char *
ascii_text(PyObject *text, Py_ssize_t *length)
{
    if (!PyUnicode_IS_ASCII(text)) return NULL;
    return PyUnicode_AsUTF8AndSize(text, length);
}

static PyObject *
validate_key_integer(PyObject *value)
{
    Py_ssize_t length;
    const char *text = ascii_text(value, &length);
    if (text == NULL && PyErr_Occurred()) return NULL;
    if (text != NULL && is_canonical_integer(text, length)) {
        PyObject *converted = PyLong_FromString(text, NULL, 10);
        if (converted != NULL) return converted;
        if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
    }
    return value_error_from("'str' value is not matching expected format of 'int'");
}

static PyObject *
validate_key_float(PyObject *value)
{
    /* the infinities and NaN, spelled as `key_spelling` writes them - a JSON number has no such */
    if (equals_word(value, "inf")) return PyFloat_FromDouble(Py_HUGE_VAL);
    if (equals_word(value, "-inf")) return PyFloat_FromDouble(-Py_HUGE_VAL);
    if (equals_word(value, "nan")) return PyFloat_FromDouble(Py_NAN);
    Py_ssize_t length;
    const char *text = ascii_text(value, &length);
    if (text == NULL && PyErr_Occurred()) return NULL;
    if (text != NULL && is_json_number(text, length)) {
        char *end;
        double number = PyOS_string_to_double(text, &end, NULL);  /* beyond the range it is infinite */
        if (number == -1.0 && PyErr_Occurred()) {
            if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
        } else if (end == text + length && isfinite(number)) {  /* beyond the range is no number */
            return PyFloat_FromDouble(number);
        }
    }
    return value_error_from("'str' value is not matching expected format of 'float'");
}

/* a literal read from the text a key spells it as, when it is no str itself - a new
 * reference, NULL without an error for none */
static PyObject *
literal_spelled_as(PyObject *literals, PyObject *value)
{
    for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(literals); i++) {
        PyObject *literal = PyTuple_GET_ITEM(literals, i);
        int equal;
        if (literal == Py_None) {
            equal = equals_word(value, "null");
        } else if (literal == Py_True) {
            equal = equals_word(value, "true");
        } else if (literal == Py_False) {
            equal = equals_word(value, "false");
        } else if (PyLong_Check(literal)) {
            PyObject *spelled = PyLong_Type.tp_repr(literal);  /* the digits, whatever an enum prints */
            if (spelled == NULL) return NULL;
            equal = PyUnicode_Compare(spelled, value) == 0;
            Py_DECREF(spelled);
            if (PyErr_Occurred()) return NULL;
        } else {
            continue;
        }
        if (equal) return Py_NewRef(literal);
    }
    return NULL;
}

static PyObject *
validate_kind(ModuleState *state, Spec *spec, PyObject *value, int flags)
{
    int ignore_extra = flags & VALIDATE_IGNORE_EXTRA;  /* nested values are no keys */
    int as_key = flags & VALIDATE_AS_KEY;
    switch (spec->kind) {
    case SPEC_ANY:
        return Py_NewRef(value);
    case SPEC_NONE:
        if (as_key && PyUnicode_Check(value) && equals_word(value, "null")) return Py_NewRef(Py_None);
        return value == Py_None ? Py_NewRef(value) : type_error("None", value);
    case SPEC_MISSING:
        return value == state->missing ? Py_NewRef(value) : type_error("Missing", value);
    case SPEC_LITERAL: {
        PyObject *accepted;
        int r = literal_match(spec->data, value, &accepted);
        if (r < 0) return NULL;
        if (r) return accepted;
        if (as_key && PyUnicode_Check(value)) {
            accepted = literal_spelled_as(spec->data, value);
            if (accepted != NULL || PyErr_Occurred()) return accepted;
        }
        PyObject *spelled = PyObject_CallOneArg(state->literal_values, spec->data);
        if (spelled == NULL) return NULL;
        PyObject *reported = reported_type(value);
        if (reported != NULL) {
            PyErr_Format(PyExc_ValueError, "'%U' is not matching any of expected literal values [%U]", reported, spelled);
            Py_DECREF(reported);
        }
        Py_DECREF(spelled);
        return NULL;
    }
    case SPEC_BOOL:
        if (PyBool_Check(value)) return Py_NewRef(value);
        if (PyLong_CheckExact(value)) {  /* 0 and 1, which json carries a flag as at times */
            int overflow;
            long number = PyLong_AsLongAndOverflow(value, &overflow);
            if (number == -1 && PyErr_Occurred()) return NULL;
            if (!overflow && (number == 0 || number == 1)) return PyBool_FromLong(number);
            PyErr_SetString(PyExc_ValueError, "'int' value is not matching any of expected values [0, 1]");
            return NULL;
        }
        if (PyFloat_Check(value)) {  /* the 0 and 1 a float holds, the way an int does */
            double number = PyFloat_AsDouble(value);
            if (number == -1.0 && PyErr_Occurred()) return NULL;
            if (number == 0.0 || number == 1.0) return PyBool_FromLong(number == 1.0);
            return type_error("bool", value);
        }
        if (PyUnicode_Check(value)) {
            /* a key is spelled as json does, a value in any case */
            if (as_key ? equals_word(value, "true") : equals_ignoring_case(value, "true")) return Py_NewRef(Py_True);
            if (as_key ? equals_word(value, "false") : equals_ignoring_case(value, "false")) return Py_NewRef(Py_False);
            PyErr_SetString(PyExc_ValueError, "'str' value is not matching any of expected values [True, False]");
            return NULL;
        }
        return type_error("bool", value);
    case SPEC_INT:
        if (PyBool_Check(value)) return type_error("int", value);
        if (PyLong_Check(value)) return Py_NewRef(value);
        if (PyFloat_Check(value)) {
            /* json writes a whole number as a float at times - up to the last one a float
             * holds without gaps */
            PyObject *number = whole_float_as_int(value);
            if (number != NULL || PyErr_Occurred()) return number;
            return type_error("int", value);
        }
        if (as_key && PyUnicode_Check(value)) return validate_key_integer(value);
        return type_error("int", value);
    case SPEC_FLOAT:
        if (PyBool_Check(value)) return type_error("float", value);
        if (PyFloat_Check(value)) return Py_NewRef(value);
        if (PyLong_Check(value)) {
            PyObject *converted = PyNumber_Float(value);
            if (converted != NULL) return converted;
            if (!PyErr_ExceptionMatches(PyExc_OverflowError)) return NULL;
            return value_error_from("'int' value is too large to be a 'float'");
        }
        if (as_key && PyUnicode_Check(value)) return validate_key_float(value);
        return type_error("float", value);
    case SPEC_STR:
        return PyUnicode_Check(value) ? Py_NewRef(value) : type_error("str", value);
    case SPEC_BYTES:
        if (PyBytes_Check(value)) return Py_NewRef(value);
        if (PyUnicode_Check(value)) {
            /* base64 - the spelling `basic_value` encodes `bytes` to, and the only one json
             * can carry. The field declares `bytes`, so a str here is unambiguous */
            return converted_str(state->b64decode, value, "'str' value is not matching expected base64 format for 'bytes'");
        }
        return type_error("bytes", value);
    case SPEC_UUID: {
        int r = PyObject_IsInstance(value, state->uuid);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        if (PyUnicode_Check(value)) return converted_str(state->uuid, value, "'str' value is not matching expected format of 'UUID'");
        return type_error("UUID", value);
    }
    case SPEC_DATETIME: {
        int r = PyObject_IsInstance(value, state->datetime);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        if (PyUnicode_Check(value)) {
            PyObject *converter = PyObject_GetAttr(state->datetime, state->str_fromisoformat);
            if (converter == NULL) return NULL;
            PyObject *converted = converted_str(converter, value, "'str' value is not matching expected ISO format for 'datetime'");
            Py_DECREF(converter);
            return converted;
        }
        return type_error("datetime", value);
    }
    case SPEC_DATE: {
        int r = PyObject_IsInstance(value, state->datetime);  /* a datetime is no date */
        if (r < 0) return NULL;
        if (r) return type_error("date", value);
        r = PyObject_IsInstance(value, state->date);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        if (PyUnicode_Check(value)) {
            PyObject *converter = PyObject_GetAttr(state->date, state->str_fromisoformat);
            if (converter == NULL) return NULL;
            PyObject *converted = converted_str(converter, value, "'str' value is not matching expected ISO format for 'date'");
            Py_DECREF(converter);
            return converted;
        }
        return type_error("date", value);
    }
    case SPEC_TIME: {
        int r = PyObject_IsInstance(value, state->time);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        if (PyUnicode_Check(value)) {
            PyObject *converter = PyObject_GetAttr(state->time, state->str_fromisoformat);
            if (converter == NULL) return NULL;
            PyObject *converted = converted_str(converter, value, "'str' value is not matching expected ISO format for 'time'");
            Py_DECREF(converter);
            return converted;
        }
        return type_error("time", value);
    }
    case SPEC_TIMEDELTA: {
        int r = PyObject_IsInstance(value, state->timedelta);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        if (PyUnicode_Check(value)) {
            /* ISO 8601 duration - the spelling `basic_value` encodes `timedelta` to */
            return converted_str(state->parse_duration, value, "'str' value is not matching expected ISO 8601 duration format for 'timedelta'");
        }
        return type_error("timedelta", value);
    }
    case SPEC_PATH: {
        int r = PyObject_IsInstance(value, state->path);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        r = PyUnicode_Check(value) ? 1 : PyObject_IsInstance(value, state->pathlike);
        if (r < 0) return NULL;
        if (r) {
            PyObject *converted = PyObject_CallOneArg(state->path, value);
            if (converted != NULL) return converted;
            if (!PyErr_ExceptionMatches(PyExc_Exception)) return NULL;
            PyObject *cause = PyErr_GetRaisedException();
            PyErr_Format(PyExc_ValueError, "'%s' value is not matching expected path format", Py_TYPE(value)->tp_name);
            PyObject *exc = PyErr_GetRaisedException();
            PyException_SetCause(exc, cause);
            PyErr_SetRaisedException(exc);
            return NULL;
        }
        return type_error("Path", value);
    }
    case SPEC_STR_ENUM: {
        int r = PyObject_IsInstance(value, spec->base);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        if (PyUnicode_Check(value)) return validate_enum_str(state, spec, value);
        return type_error_of(spec->base, value);
    }
    case SPEC_INT_ENUM: {
        int r = PyObject_IsInstance(value, spec->base);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        if (!PyBool_Check(value) && (PyLong_Check(value) || PyUnicode_Check(value))) {
            return validate_enum_int(state, spec, value, as_key);
        }
        if (PyFloat_Check(value)) {  /* the int a whole number of a float is, its member is found as for the int */
            PyObject *number = whole_float_as_int(value);
            if (number != NULL) {
                PyObject *member = validate_enum_int(state, spec, number, 0);
                Py_DECREF(number);
                return member;
            }
            if (PyErr_Occurred()) return NULL;
        }
        return type_error_of(spec->base, value);
    }
    case SPEC_TUPLE: {
        if (is_text_like(value)) return type_error("tuple", value);
        int owned;
        PyObject *items = sequence_snapshot(state, value, &owned);
        if (items == NULL) return PyErr_Occurred() ? NULL : type_error("tuple", value);
        if (PyTuple_GET_SIZE(items) != spec->count) {
            PyErr_Format(PyExc_ValueError, "'%s' of length %zd does not match expected tuple length %zd",
                         Py_TYPE(value)->tp_name, PyTuple_GET_SIZE(items), spec->count);
            Py_DECREF(items);
            return NULL;
        }
        PyObject *result = validate_elements(state, spec, ELEMENTS_POSITIONAL, items, owned, ignore_extra);
        Py_DECREF(items);
        return result;
    }
    case SPEC_OPEN_TUPLE: {
        if (is_text_like(value)) return type_error("tuple", value);
        int owned;
        PyObject *items = sequence_snapshot(state, value, &owned);
        if (items == NULL) return PyErr_Occurred() ? NULL : type_error("tuple", value);
        if (PyTuple_GET_SIZE(items) < spec->count - 1) {
            PyErr_Format(PyExc_ValueError, "'%s' of length %zd is shorter than the %zd elements the tuple has to start and end with",
                         Py_TYPE(value)->tp_name, PyTuple_GET_SIZE(items), spec->count - 1);
            Py_DECREF(items);
            return NULL;
        }
        PyObject *result = validate_elements(state, spec, ELEMENTS_OPEN, items, owned, ignore_extra);
        Py_DECREF(items);
        return result;
    }
    case SPEC_SEQUENCE: {
        if (is_text_like(value)) return type_error("Sequence", value);
        int owned;
        PyObject *items = sequence_snapshot(state, value, &owned);
        if (items == NULL) return PyErr_Occurred() ? NULL : type_error("Sequence", value);
        PyObject *result = validate_elements(state, spec, ELEMENTS_SAME, items, owned, ignore_extra);
        Py_DECREF(items);
        return result;
    }
    case SPEC_SET: {
        if (is_text_like(value)) return type_error("Set", value);
        int owned;
        PyObject *items = set_snapshot(state, value, &owned);
        if (items == NULL) return PyErr_Occurred() ? NULL : type_error("Set", value);
        /* the snapshot of a frozenset is not changed in place - it would hide a converted
         * element, and the frozenset itself would be returned with it unconverted. Handed
         * back as it came when nothing converts, it is only let go of below */
        int given_frozen = PyFrozenSet_CheckExact(value);
        PyObject *checked = validate_elements(state, spec, ELEMENTS_SAME, items, owned && !given_frozen, ignore_extra);
        int unchanged = checked == items;
        Py_DECREF(items);
        if (checked == NULL) return NULL;
        if (unchanged && given_frozen) {
            Py_DECREF(checked);
            return Py_NewRef(value);
        }
        PyObject *frozen = PyFrozenSet_New(checked);
        Py_DECREF(checked);
        return frozen;
    }
    case SPEC_MAPPING:
        return validate_mapping(state, spec, value, ignore_extra);
    case SPEC_META: {
        int r = PyObject_IsInstance(value, state->meta);
        if (r < 0) return NULL;
        if (r) return Py_NewRef(value);
        r = PyAnyDict_Check(value) ? 1 : PyObject_IsInstance(value, state->mapping);
        if (r < 0) return NULL;
        if (r) return PyObject_CallMethodOneArg(state->meta, state->str_validate, value);
        return type_error("Meta", value);
    }
    case SPEC_TYPED_DICT:
        return validate_typed_dict(state, spec, value, ignore_extra);
    case SPEC_STATE:
        return struct_validate_value(state, spec->base, value, ignore_extra);
    case SPEC_CUSTOM_STATE:
        return PyObject_CallMethodOneArg(spec->base, state->str_validate, value);
    case SPEC_CUSTOM: {
        /* a class providing its own `validate` converts the input as the innermost step */
        PyObject *validated;
        PyObject *validate;
        if (PyObject_GetOptionalAttr(spec->base, state->str_validate, &validate) < 0) return NULL;
        if (validate != NULL) {
            validated = PyObject_CallOneArg(validate, value);
            Py_DECREF(validate);
            if (validated == NULL) return NULL;
        } else {
            validated = Py_NewRef(value);
        }
        int r = PyObject_IsInstance(validated, spec->base);
        if (r > 0) return validated;
        if (r == 0) type_error_of(spec->base, validated);
        Py_DECREF(validated);
        return NULL;
    }
    case SPEC_FUNCTION: {
        int callable = PyCallable_Check(value);
        int r = callable ? function_accepts(state, spec, value) : 0;
        if (r > 0) return Py_NewRef(value);
        if (r < 0) return NULL;
        PyObject *reported = reported_type(value);
        if (reported == NULL) return NULL;
        if (callable) {
            PyErr_Format(PyExc_TypeError, "'%U' is not matching expected function type - it can't be called %U",
                reported, spec->signature->description);
        } else {
            PyErr_Format(PyExc_TypeError, "'%U' is not matching expected function type", reported);
        }
        Py_DECREF(reported);
        return NULL;
    }
    case SPEC_UNION:
        return validate_union(state, spec, value, flags);
    case SPEC_VALIDABLE:
        return validate_spec(state, spec->children[0], value, flags);  /* `validating` ran already */
    case SPEC_ALIAS: {
        Spec *target = alias_target(state, spec);
        return target == NULL ? NULL : validate_spec(state, target, value, flags);
    }
    default:
        PyErr_Format(PyExc_TypeError, "unknown spec kind %d", spec->kind);
        return NULL;
    }
}

static PyObject *
validate_spec_unbounded(ModuleState *state, Spec *spec, PyObject *value, int flags)
{
    if (value == state->missing && (spec->validating != NULL || spec->verifying != NULL)) {
        /* `Missing` is no value to validate or verify, where the annotation admits it */
        int accepted = spec_accepts_missing(state, spec, NULL, MISSING_OUTERMOST);
        if (accepted < 0) return NULL;
        if (accepted > 0) return Py_NewRef(value);
    }
    PyObject *raw = value;
    if (spec->validating != NULL) {
        raw = PyObject_CallOneArg(spec->validating, value);
        if (raw == NULL) return NULL;
    }
    PyObject *result = validate_kind(state, spec, raw, flags);
    if (raw != value) Py_DECREF(raw);
    if (result != NULL && spec->verifying != NULL) {
        PyObject *verified = PyObject_CallOneArg(spec->verifying, result);
        Py_DECREF(result);
        result = verified;
    }
    return result;
}

/* the value a spec accepts for the one given - a new reference, NULL with the error set */
static PyObject *
validate_spec(ModuleState *state, Spec *spec, PyObject *value, int flags)
{
    if (!spec->nested) return validate_spec_unbounded(state, spec, value, flags);  /* a leaf recurses into nothing */
    if (Py_EnterRecursiveCall(" while validating a value")) return NULL;
    PyObject *result = validate_spec_unbounded(state, spec, value, flags);
    Py_LeaveRecursiveCall();
    return result;
}

/* validate(spec, value) - the value as the spec accepts it */
static PyObject *
validate_native(PyObject *mod, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 2) {
        PyErr_SetString(PyExc_TypeError, "validate expects a spec and a value");
        return NULL;
    }
    ModuleState *state = module_state(mod);
    Spec *spec = spec_of(state, args[0]);
    if (spec == NULL) return NULL;
    return validate_spec(state, spec, args[1], 0);
}

/* check(spec, value) - whether the value is accepted as it is */
static PyObject *
check_native(PyObject *mod, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 2) {
        PyErr_SetString(PyExc_TypeError, "check expects a spec and a value");
        return NULL;
    }
    ModuleState *state = module_state(mod);
    Spec *spec = spec_of(state, args[0]);
    if (spec == NULL) return NULL;
    int r = spec_check(state, spec, args[1]);
    if (r < 0) return NULL;
    return PyBool_FromLong(r);
}


/* ------------------------------------------- omitting a value */

struct MissingWalk {
    struct MissingWalk *outer;
    Spec *spec;
};

/*
 * Whether a spec validates `Missing`, which is what omitting a value yields - 1, 0, or -1 with an
 * error set. No validator or verifier is run to tell: a validator receives the raw value and a
 * verifier the validated one, either may refuse `Missing` or replace it - so a spec holding one
 * does not accept it, and neither does one validating itself, a class with a `validate` of its own
 * included. The one exception is the outermost spec of an annotation: its own validators and
 * verifiers are never run for `Missing`, so a union within it, `int | Missing` under a `Verifier`,
 * accepts it - through an explicit `Missing` alternative only, not through `Any`, a class, a
 * protocol or a literal which happen to match it. Other code of the user may still run while it is
 * told: the comparison of a literal,
 * the lookup of `validate` on a class (a descriptor or a metaclass), `isinstance` against a class
 * (an `__instancecheck__`, an ABC or a Protocol), and resolving an alias, which describes its
 * annotation. The walk stays within the unions and the aliases, which an alias referring back to
 * itself may only leave through another alternative.
 */
static int
spec_accepts_missing(ModuleState *state, Spec *spec, MissingWalk *outer, int mode)
{
    if (spec->validating != NULL || spec->verifying != NULL) {
        if (mode == MISSING_CHECKED || mode == MISSING_ALTERNATIVE) return 0;
        mode = MISSING_UNCHECKED;
    }
    for (MissingWalk *walked = outer; walked != NULL; walked = walked->outer) {
        if (walked->spec == spec) return 0;
    }
    switch (spec->kind) {
    case SPEC_MISSING:
        return mode != MISSING_UNCHECKED;  /* an annotation of nothing else is no optional one */
    case SPEC_ANY:
        return mode == MISSING_CHECKED || mode == MISSING_OUTERMOST;
    case SPEC_LITERAL: {
        if (mode == MISSING_UNCHECKED || mode == MISSING_ALTERNATIVE) return 0;
        PyObject *accepted;
        int r = literal_match(spec->data, state->missing, &accepted);
        if (r > 0) Py_DECREF(accepted);
        return r;
    }
    case SPEC_CUSTOM: {
        if (mode == MISSING_UNCHECKED || mode == MISSING_ALTERNATIVE) return 0;
        PyObject *validate;
        if (PyObject_GetOptionalAttr(spec->base, state->str_validate, &validate) < 0) return -1;
        if (validate != NULL) {
            Py_DECREF(validate);
            return 0;
        }
        int r = PyObject_IsInstance(state->missing, spec->base);
        if (r < 0 && PyErr_ExceptionMatches(PyExc_TypeError)) {  /* not a class a value can be checked against */
            PyErr_Clear();
            return 0;
        }
        return r;
    }
    case SPEC_UNION: {
        MissingWalk walk = {outer, spec};
        int alternative = (mode == MISSING_UNCHECKED || mode == MISSING_ALTERNATIVE)
            ? MISSING_ALTERNATIVE
            : MISSING_CHECKED;
        for (Py_ssize_t i = 0; i < spec->count; i++) {
            int r = spec_accepts_missing(state, spec->children[i], &walk, alternative);
            if (r != 0) return r;
        }
        return 0;
    }
    case SPEC_ALIAS: {
        Spec *target = alias_target(state, spec);
        if (target == NULL) return -1;
        MissingWalk walk = {outer, spec};
        return spec_accepts_missing(state, target, &walk, mode);
    }
    case SPEC_NONE:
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
    case SPEC_SET:
    case SPEC_MAPPING:
    case SPEC_META:
    case SPEC_TYPED_DICT:
    case SPEC_STATE:
    case SPEC_CUSTOM_STATE:
    case SPEC_FUNCTION:
        return 0;
    case SPEC_VALIDABLE: {
        MissingWalk walk = {outer, spec};
        return spec_accepts_missing(state, spec->children[0], &walk, mode);
    }
    }
    Py_UNREACHABLE();
}

/* accepts_missing(spec) - whether omitting a value is accepted, with no validator run, but the
 * other code of the user spec_accepts_missing lists possibly run */
static PyObject *
accepts_missing_native(PyObject *mod, PyObject *spec_object)
{
    ModuleState *state = module_state(mod);
    Spec *spec = spec_of(state, spec_object);
    if (spec == NULL) return NULL;
    if (Py_EnterRecursiveCall(" while checking for Missing")) return NULL;
    int r = spec_accepts_missing(state, spec, NULL, MISSING_OUTERMOST);
    Py_LeaveRecursiveCall();
    if (r < 0) return NULL;
    return PyBool_FromLong(r);
}
