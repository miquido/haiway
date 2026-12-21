/* ------------------------------------------------------- serialization */

/*
 * The conversion of a value graph, the way the Python walk does it - with the
 * leaves and everything this does not know the spelling of left to it. The path of
 * a value is only ever needed to word an error, so it is kept as a chain of the
 * steps taken, and spelled when something has to be told it.
 */
typedef struct PathNode {
    struct PathNode *parent;
    PyObject *key;      /* the key of the step, or NULL for an index */
    Py_ssize_t index;
} PathNode;

static PyObject *
path_tuple(PathNode *node, PyObject *prefix)
{
    Py_ssize_t depth = 0;
    for (PathNode *n = node; n != NULL; n = n->parent) depth++;
    Py_ssize_t head = PyTuple_GET_SIZE(prefix);
    PyObject *result = untracked_tuple(head + depth);  /* the str of a key is code of the user */
    if (result == NULL) return NULL;
    for (Py_ssize_t i = 0; i < head; i++) PyTuple_SET_ITEM(result, i, Py_NewRef(PyTuple_GET_ITEM(prefix, i)));
    Py_ssize_t at = head + depth - 1;
    for (PathNode *n = node; n != NULL; n = n->parent, at--) {
        PyObject *step;
        if (n->key != NULL) {
            PyObject *text = PyObject_Str(n->key);
            step = text == NULL ? NULL : PyUnicode_FromFormat("[\"%U\"]", text);
            Py_XDECREF(text);
        } else {
            step = PyUnicode_FromFormat("[%zd]", n->index);
        }
        if (step == NULL) {
            Py_DECREF(result);
            return NULL;
        }
        PyTuple_SET_ITEM(result, at, step);
    }
    track_whole(result);
    return result;
}

/* what a basic value is already - a `str` or an `int`, which an enum of either is too */
static inline int
is_basic_leaf(PyObject *value)
{
    return value == Py_None || PyUnicode_Check(value) || PyLong_Check(value) || PyFloat_Check(value);
}

/* what the conversion to a mapping leaves as it is - the bytes with it */
static inline int
is_mapping_leaf(PyObject *value)
{
    return is_basic_leaf(value) || PyBytes_Check(value);
}

/* an instance of one of the types, told by the type itself first - a subclass through isinstance */
static inline int
instance_of(PyObject *value, PyObject *type)
{
    if (Py_IS_TYPE(value, (PyTypeObject *)type)) return 1;
    return PyObject_IsInstance(value, type);
}

/*
 * The spellings of the values met most, written here rather than by the Python methods
 * which spell them - `str` of a UUID is Python code, and `isoformat` asks the timezone for
 * its offset through a call. Exactly what those write, for the exact types only: a
 * subclass may spell itself otherwise. Each is NULL without an error for a value it does
 * not spell - left to the method.
 */
static PyObject *
uuid_spelling(ModuleState *state, PyObject *value)
{
    /* the number is read off its slot, which `object.__setattr__` could have rebound */
    PyObject *number = PyObject_GetAttr(value, state->str_int);
    if (number == NULL) {
        PyErr_Clear();
        return NULL;
    }
    unsigned char bytes[16];
    Py_ssize_t size = PyLong_CheckExact(number)
        ? PyLong_AsNativeBytes(number, bytes, sizeof(bytes),
              Py_ASNATIVEBYTES_BIG_ENDIAN | Py_ASNATIVEBYTES_UNSIGNED_BUFFER | Py_ASNATIVEBYTES_REJECT_NEGATIVE)
        : -1;
    Py_DECREF(number);
    if (size < 0 || size > (Py_ssize_t)sizeof(bytes)) {
        PyErr_Clear();
        return NULL;
    }
    static const char digits[] = "0123456789abcdef";
    char text[36];
    Py_ssize_t at = 0;
    for (int i = 0; i < 16; i++) {
        if (i == 4 || i == 6 || i == 8 || i == 10) text[at++] = '-';
        text[at++] = digits[bytes[i] >> 4];
        text[at++] = digits[bytes[i] & 0x0F];
    }
    return PyUnicode_FromStringAndSize(text, at);
}

static PyObject *
datetime_spelling(PyObject *value)
{
    PyObject *tzinfo = PyDateTime_DATE_GET_TZINFO(value);
    const char *offset;
    if (tzinfo == Py_None) offset = "";
    else if (tzinfo == PyDateTime_TimeZone_UTC) offset = "+00:00";
    else return NULL;  /* any other offset is the timezone's to tell */
    char text[48];
    int microsecond = PyDateTime_DATE_GET_MICROSECOND(value);
    int length = microsecond
        ? snprintf(text, sizeof(text), "%04d-%02d-%02dT%02d:%02d:%02d.%06d%s", PyDateTime_GET_YEAR(value),
              PyDateTime_GET_MONTH(value), PyDateTime_GET_DAY(value), PyDateTime_DATE_GET_HOUR(value),
              PyDateTime_DATE_GET_MINUTE(value), PyDateTime_DATE_GET_SECOND(value), microsecond, offset)
        : snprintf(text, sizeof(text), "%04d-%02d-%02dT%02d:%02d:%02d%s", PyDateTime_GET_YEAR(value),
              PyDateTime_GET_MONTH(value), PyDateTime_GET_DAY(value), PyDateTime_DATE_GET_HOUR(value),
              PyDateTime_DATE_GET_MINUTE(value), PyDateTime_DATE_GET_SECOND(value), offset);
    return PyUnicode_FromStringAndSize(text, length);
}

static PyObject *
date_spelling(PyObject *value)
{
    char text[16];
    int length = snprintf(text, sizeof(text), "%04d-%02d-%02d", PyDateTime_GET_YEAR(value),
        PyDateTime_GET_MONTH(value), PyDateTime_GET_DAY(value));
    return PyUnicode_FromStringAndSize(text, length);
}

static PyObject *
time_spelling(PyObject *value)
{
    if (PyDateTime_TIME_GET_TZINFO(value) != Py_None) return NULL;
    char text[24];
    int microsecond = PyDateTime_TIME_GET_MICROSECOND(value);
    int length = microsecond
        ? snprintf(text, sizeof(text), "%02d:%02d:%02d.%06d", PyDateTime_TIME_GET_HOUR(value),
              PyDateTime_TIME_GET_MINUTE(value), PyDateTime_TIME_GET_SECOND(value), microsecond)
        : snprintf(text, sizeof(text), "%02d:%02d:%02d", PyDateTime_TIME_GET_HOUR(value),
              PyDateTime_TIME_GET_MINUTE(value), PyDateTime_TIME_GET_SECOND(value));
    return PyUnicode_FromStringAndSize(text, length);
}

/* the spelling a method gives, which is code of the user for a subclass - so that it is a
 * str is checked rather than assumed, as what reads it reads the text of a str */
static PyObject *
spelled_by_method(PyObject *value, PyObject *method)
{
    PyObject *spelled = PyObject_CallMethodNoArgs(value, method);
    if (spelled == NULL || PyUnicode_Check(spelled)) return spelled;
    PyErr_Format(PyExc_TypeError, "%U of '%s' returned non-str (type %s)", method, Py_TYPE(value)->tp_name,
                 Py_TYPE(spelled)->tp_name);
    Py_DECREF(spelled);
    return NULL;
}

/* the spelling of a value which has one of its own, a new reference - NULL with no error for none */
static PyObject *
native_spelling(ModuleState *state, PyObject *value)
{
    PyObject *spelled = NULL;
    if (Py_IS_TYPE(value, (PyTypeObject *)state->uuid)) {
        spelled = uuid_spelling(state, value);
        return spelled != NULL ? spelled : PyObject_Str(value);
    }
    if (Py_IS_TYPE(value, (PyTypeObject *)state->datetime)) spelled = datetime_spelling(value);
    else if (Py_IS_TYPE(value, (PyTypeObject *)state->date)) spelled = date_spelling(value);
    else if (Py_IS_TYPE(value, (PyTypeObject *)state->time)) spelled = time_spelling(value);
    if (spelled != NULL || PyErr_Occurred()) return spelled;

    int r = instance_of(value, state->uuid);
    if (r < 0) return NULL;
    if (r) return PyObject_Str(value);

    r = instance_of(value, state->datetime);
    if (r == 0) r = instance_of(value, state->date);
    if (r == 0) r = instance_of(value, state->time);
    if (r < 0) return NULL;
    if (r) return spelled_by_method(value, state->str_isoformat);

    r = instance_of(value, state->path);
    if (r < 0) return NULL;
    if (r) return spelled_by_method(value, state->str_as_posix);

    return NULL;
}

/*
 * The items of a mapping walked as a dictionary - a dictionary through a snapshot, as
 * nothing here reads what another thread could be changing while the values are
 * converted, a frozendict as it is. `dict` is what is walked, NULL for anything else.
 */
static PyObject *
dict_source(PyObject *value)
{
    if (PyFrozenDict_Check(value)) return Py_NewRef(value);
    if (PyDict_Check(value)) return PyDict_Copy(value);
    return NULL;
}

/* the keys of a mapping which are spelled alike - the one rule of it, whoever walks the mapping */
static void
report_colliding_keys(void)
{
    PyErr_SetString(PyExc_ValueError, "Keys of a mapping are the same once spelled as keys of json");
}

/*
 * The spelling of a key as a key of json, for the keys which have no text of their own - a bool,
 * None, an int or a float, an enum of one of those included. NULL without an error for any other
 * key, which is spelled by the basic conversion of its value. An int is spelled as `json.dumps`
 * spells it, a float as `repr` does - the infinities and nan included, which json has no number
 * for, but a key has the text of.
 */
static PyObject *
key_spelling(PyObject *key)
{
    if (key == Py_None) return PyUnicode_FromString("null");
    if (key == Py_True) return PyUnicode_FromString("true");
    if (key == Py_False) return PyUnicode_FromString("false");
    if (PyLong_Check(key)) return PyLong_Type.tp_repr(key);
    if (PyFloat_Check(key)) return PyFloat_Type.tp_repr(key);
    return NULL;
}

/* key_spelling(key) - the spelling, or None for a key which has none of its own */
static PyObject *
key_spelling_native(PyObject *mod, PyObject *key)
{
    PyObject *spelled = key_spelling(key);
    if (spelled == NULL && !PyErr_Occurred()) Py_RETURN_NONE;
    return spelled;
}

/* spelled_once(spelled, key) - takes the spelling of a key in, raises when it was taken already */
static PyObject *
spelled_once_native(PyObject *mod, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 2) {
        PyErr_SetString(PyExc_TypeError, "spelled_once expects a set and a key");
        return NULL;
    }
    if (!PySet_Check(args[0])) {
        PyErr_Format(PyExc_TypeError, "spelled_once expects a set, not %.100s", Py_TYPE(args[0])->tp_name);
        return NULL;
    }
    int taken = PySet_Contains(args[0], args[1]);
    if (taken < 0) return NULL;
    if (taken) {
        report_colliding_keys();
        return NULL;
    }
    if (PySet_Add(args[0], args[1]) < 0) return NULL;
    Py_RETURN_NONE;
}

static PyObject *basic_convert_unbounded(ModuleState *state, PyObject *value, int strict, PathNode *node, PyObject *prefix);

static PyObject *
basic_convert(ModuleState *state, PyObject *value, int strict, PathNode *node, PyObject *prefix)
{
    if (Py_EnterRecursiveCall(" while converting a State")) return NULL;
    PyObject *result = basic_convert_unbounded(state, value, strict, node, prefix);
    Py_LeaveRecursiveCall();
    return result;
}

static PyObject *
basic_struct(ModuleState *state, PyObject *self, int strict, PathNode *node, PyObject *prefix)
{
    CompiledPlan *plan = plan_or_error(Py_TYPE(self));
    if (plan == NULL) return NULL;
    PyObject *result = PyDict_New();
    if (result == NULL) return NULL;
    Py_ssize_t n = plan->count;
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *value = ITEM_LOAD(ITEMS(self), i);  /* bound once, for good - read as it is */
        if (value == NULL) {
            not_initialized(Py_TYPE(self));
            Py_DECREF(result);
            return NULL;
        }
        if (value == state->missing) continue;
        FieldPlan *field = &plan->fields[i];
        PyObject *key = field_key(field);
        PathNode step = {node, key, 0};
        PyObject *converted = basic_convert(state, value, strict, &step, prefix);
        if (converted == NULL || PyDict_SetItem(result, key, converted) < 0) {
            Py_XDECREF(converted);
            Py_DECREF(result);
            return NULL;
        }
        Py_DECREF(converted);
    }
    PyObject *mapped = PyObject_CallOneArg(state->map, result);
    Py_DECREF(result);
    return mapped;
}

static PyObject *
basic_convert_unbounded(ModuleState *state, PyObject *value, int strict, PathNode *node, PyObject *prefix)
{
    if (is_basic_leaf(value)) return Py_NewRef(value);
    if (is_struct(state, value)) return basic_struct(state, value, strict, node, prefix);

    if (PyTuple_CheckExact(value) || PyList_CheckExact(value)) {
        PyObject *items = PySequence_Tuple(value);  /* a snapshot of a list, the tuple itself otherwise */
        if (items == NULL) return NULL;
        Py_ssize_t n = PyTuple_GET_SIZE(items);
        PyObject *result = untracked_tuple(n);
        if (result == NULL) {
            Py_DECREF(items);
            return NULL;
        }
        for (Py_ssize_t i = 0; i < n; i++) {
            PathNode step = {node, NULL, i};
            PyObject *converted = basic_convert(state, PyTuple_GET_ITEM(items, i), strict, &step, prefix);
            if (converted == NULL) {
                Py_DECREF(items);
                Py_DECREF(result);
                return NULL;
            }
            PyTuple_SET_ITEM(result, i, converted);
        }
        Py_DECREF(items);
        track_whole(result);
        return result;
    }

    /* a dictionary first - it has no spelling of its own, which is told by five checks */
    PyObject *source = dict_source(value);
    if (source == NULL && PyErr_Occurred()) return NULL;
    if (source != NULL) {
        PyObject *result = PyDict_New();
        if (result == NULL) {
            Py_DECREF(source);
            return NULL;
        }
        PyObject *key;
        PyObject *item;
        Py_ssize_t position = 0;
        while (PyDict_Next(source, &position, &key, &item)) {
            PyObject *key_basic;
            if (PyUnicode_CheckExact(key)) {
                key_basic = Py_NewRef(key);
            } else {
                key_basic = key_spelling(key);
                if (key_basic == NULL) {
                    if (PyErr_Occurred()) goto items_fail;
                    PyObject *path = path_tuple(node, prefix);
                    if (path == NULL) goto items_fail;
                    key_basic = PyObject_CallFunction(state->basic_key, "OOO", key, strict ? Py_True : Py_False, path);
                    Py_DECREF(path);
                    if (key_basic == NULL) goto items_fail;
                }
            }
            int taken = PyDict_Contains(result, key_basic);  /* two keys spelled alike */
            if (taken != 0) {
                if (taken > 0) report_colliding_keys();
                Py_DECREF(key_basic);
                goto items_fail;
            }
            PathNode step = {node, key_basic, 0};
            PyObject *converted = basic_convert(state, item, strict, &step, prefix);
            if (converted == NULL || PyDict_SetItem(result, key_basic, converted) < 0) {
                Py_XDECREF(converted);
                Py_DECREF(key_basic);
                goto items_fail;
            }
            Py_DECREF(converted);
            Py_DECREF(key_basic);
        }
        Py_DECREF(source);
        PyObject *mapped = PyObject_CallOneArg(state->map, result);
        Py_DECREF(result);
        return mapped;
items_fail:
        Py_DECREF(source);
        Py_DECREF(result);
        return NULL;
    }

    PyObject *spelled = native_spelling(state, value);
    if (spelled != NULL || PyErr_Occurred()) return spelled;

    /* everything else is for the leaf table and the less common containers of Python */
    PyObject *path = path_tuple(node, prefix);
    if (path == NULL) return NULL;
    PyObject *converted = PyObject_CallFunction(state->basic_value, "OOO", value, strict ? Py_True : Py_False, path);
    Py_DECREF(path);
    return converted;
}

/* basic_object(instance, strict, path) */
static PyObject *
basic_object(PyObject *mod, PyObject *args)
{
    ModuleState *state = module_state(mod);
    PyObject *self;
    int strict;
    PyObject *prefix;
    if (!PyArg_ParseTuple(args, "OpO!", &self, &strict, &PyTuple_Type, &prefix)) return NULL;
    if (!is_struct(state, self)) {
        PyErr_SetString(PyExc_TypeError, "basic_object expects a State");
        return NULL;
    }
    return basic_struct(state, self, strict, NULL, prefix);
}

/* a uuid, a date or a path - 1 for what can't change and has no copy to make, 0 otherwise */
static int
is_known_immutable(ModuleState *state, PyObject *value)
{
    int r = instance_of(value, state->uuid);
    if (r != 0) return r;
    r = instance_of(value, state->temporal);
    if (r != 0) return r;
    return instance_of(value, state->path);
}

static PyObject *recursive_convert_unbounded(ModuleState *state, PyObject *value);

static PyObject *
recursive_convert(ModuleState *state, PyObject *value)
{
    if (Py_EnterRecursiveCall(" while converting a State")) return NULL;
    PyObject *result = recursive_convert_unbounded(state, value);
    Py_LeaveRecursiveCall();
    return result;
}

static PyObject *
recursive_struct(ModuleState *state, PyObject *self, int recursive)
{
    CompiledPlan *plan = plan_or_error(Py_TYPE(self));
    if (plan == NULL) return NULL;
    PyObject *result = PyDict_New();
    if (result == NULL) return NULL;
    Py_ssize_t n = plan->count;
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *value = ITEM_LOAD(ITEMS(self), i);  /* bound once, for good - read as it is */
        if (value == NULL) {
            not_initialized(Py_TYPE(self));
            Py_DECREF(result);
            return NULL;
        }
        if (value == state->missing) continue;
        PyObject *key = field_key(&plan->fields[i]);
        PyObject *converted = recursive ? recursive_convert(state, value) : Py_NewRef(value);
        if (converted == NULL || PyDict_SetItem(result, key, converted) < 0) {
            Py_XDECREF(converted);
            Py_DECREF(result);
            return NULL;
        }
        Py_DECREF(converted);
    }
    return result;
}

static PyObject *
recursive_convert_unbounded(ModuleState *state, PyObject *value)
{
    if (is_mapping_leaf(value)) return Py_NewRef(value);
    if (is_struct(state, value)) return recursive_struct(state, value, 1);

    if (PyTuple_CheckExact(value) || PyList_CheckExact(value)) {
        PyObject *items = PySequence_Tuple(value);  /* a snapshot of a list, the tuple itself otherwise */
        if (items == NULL) return NULL;
        Py_ssize_t n = PyTuple_GET_SIZE(items);
        PyObject *result = PyList_New(n);
        if (result == NULL) {
            Py_DECREF(items);
            return NULL;
        }
        PyObject_GC_UnTrack(result);  /* until it is whole, see `untracked_tuple` */
        for (Py_ssize_t i = 0; i < n; i++) {
            PyObject *converted = recursive_convert(state, PyTuple_GET_ITEM(items, i));
            if (converted == NULL) {
                Py_DECREF(items);
                Py_DECREF(result);
                return NULL;
            }
            PyList_SET_ITEM(result, i, converted);
        }
        Py_DECREF(items);
        PyObject_GC_Track(result);  /* a list can be changed to lead back, it is tracked whatever it holds */
        return result;
    }

    PyObject *source = dict_source(value);
    if (source == NULL && PyErr_Occurred()) return NULL;
    if (source != NULL) {
        PyObject *result = PyDict_New();
        if (result == NULL) {
            Py_DECREF(source);
            return NULL;
        }
        PyObject *key;
        PyObject *item;
        Py_ssize_t position = 0;
        while (PyDict_Next(source, &position, &key, &item)) {
            PyObject *converted = recursive_convert(state, item);
            if (converted == NULL || PyDict_SetItem(result, key, converted) < 0) {
                Py_XDECREF(converted);
                Py_DECREF(source);
                Py_DECREF(result);
                return NULL;
            }
            Py_DECREF(converted);
        }
        Py_DECREF(source);
        return result;
    }

    int immutable = is_known_immutable(state, value);
    if (immutable < 0) return NULL;
    if (immutable) return Py_NewRef(value);

    return PyObject_CallOneArg(state->recursive, value);
}

/* to_mapping(instance, recursive) */
static PyObject *
to_mapping(PyObject *mod, PyObject *args)
{
    ModuleState *state = module_state(mod);
    PyObject *self;
    int recursive;
    if (!PyArg_ParseTuple(args, "Op", &self, &recursive)) return NULL;
    if (!is_struct(state, self)) {
        PyErr_SetString(PyExc_TypeError, "to_mapping expects a State");
        return NULL;
    }
    return recursive_struct(state, self, recursive);
}
