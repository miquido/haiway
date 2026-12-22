/* ---------------------------------------------------------- construction */

static PyObject *
struct_new(PyTypeObject *type, PyObject *args, PyObject *kwargs)
{
    /* only the storage is allocated here - binding the values is what __init__ does,
     * which is what lets a class declare an __init__ of its own and delegate to it */
    if (plan_or_error(type) == NULL) return NULL;
    return type->tp_alloc(type, 0);
}

/*
 * The value given for an attribute, by its name or by its alias - a new reference, NULL
 * when it was not given. Both at once is ambiguous, which is an error.
 */
static PyObject *
given_value(PyObject *kwargs, FieldPlan *field, Py_ssize_t *consumed, CompiledPlan *plan, PyTypeObject *type, int *error)
{
    PyObject *value = NULL;
    if (field->alias != NULL) {
        int r = PyDict_GetItemRef(kwargs, field->alias, &value);
        if (r < 0) {
            *error = 1;
            return NULL;
        }
        if (r > 0) {
            (*consumed)++;
            int both = PyDict_Contains(kwargs, field->name);
            if (both != 0) {
                Py_DECREF(value);
                if (both > 0) raise_key_error(plan->state, type, kwargs);
                *error = 1;
                return NULL;
            }
            return value;
        }
    }
    int r = PyDict_GetItemRef(kwargs, field->name, &value);
    if (r < 0) {
        *error = 1;
        return NULL;
    }
    if (r > 0) (*consumed)++;
    return value;
}

/* the values of every attribute, validated, in `values` - 0 with an error set on failure */
static int
bind_values(CompiledPlan *plan, PyTypeObject *type, PyObject *kwargs, PyObject **values, int ignore_extra)
{
    Py_ssize_t n = plan->count;
    Py_ssize_t consumed = 0;
    int error = 0;
    for (Py_ssize_t i = 0; i < n; i++) values[i] = NULL;

    for (Py_ssize_t i = 0; i < n; i++) {
        FieldPlan *field = &plan->fields[i];
        PyObject *value = kwargs == NULL ? NULL : given_value(kwargs, field, &consumed, plan, type, &error);
        if (error) goto fail;

        PyObject *validated;
        if (value != NULL) {
            validated = validate_field(field, plan, value, ignore_extra);
            Py_DECREF(value);
        } else {
            validated = field_default(field);
        }
        if (validated == NULL) {
            report_failure(plan->state, type, kwargs, field->name);
            goto fail;
        }
        values[i] = validated;
    }

    if (kwargs != NULL && consumed != PyDict_GET_SIZE(kwargs)) {
        raise_key_error(plan->state, type, kwargs);
        goto fail;
    }
    return 1;

fail:
    for (Py_ssize_t i = 0; i < n; i++) Py_CLEAR(values[i]);
    return 0;
}

/* whether any value is bound already - an instance is initialized once */
static inline int
any_bound(PyObject **items, Py_ssize_t n)
{
    for (Py_ssize_t i = 0; i < n; i++) {
        if (ITEM_LOAD(items, i) != NULL) return 1;
    }
    return 0;
}

/* binds the values of an instance - nested ones are validated leaving out the keys which are
 * not attributes when `ignore_extra`, which keys of `kwargs` have been left out of already */
static int
init_instance(PyObject *obj, PyObject *args, PyObject *kwargs, int ignore_extra)
{
    PyTypeObject *type = Py_TYPE(obj);
    if (PyTuple_GET_SIZE(args) != 0) {
        PyErr_Format(PyExc_TypeError, "%s takes keyword arguments only", type->tp_name);
        return -1;
    }
    CompiledPlan *plan = plan_or_error(type);
    if (plan == NULL) return -1;
    Py_ssize_t n = plan->count;
    PyObject **items = ITEMS(obj);
    if (any_bound(items, n)) {
        PyErr_Format(PyExc_TypeError, "%s is initialized already and immutable", type->tp_name);
        return -1;
    }

    /* the values are validated first, with nothing bound - and bound all at once */
    PyObject *stack[FAST_MAX_FIELDS];
    PyObject **values = n <= FAST_MAX_FIELDS ? stack : PyMem_Malloc((size_t)n * sizeof(PyObject *));
    if (values == NULL) {
        PyErr_NoMemory();
        return -1;
    }
    int bound = 0;
    if (bind_values(plan, type, kwargs, values, ignore_extra)) {
        Py_BEGIN_CRITICAL_SECTION(obj);
        if (!any_bound(items, n)) {
            /* a reader takes no lock - what it finds bound is whole, and it finds nothing
             * for what is not bound yet, which it does not take for Missing */
            for (Py_ssize_t i = 0; i < n; i++) ITEM_STORE(items, i, values[i]);
            bound = 1;
        }
        Py_END_CRITICAL_SECTION();
        if (!bound) {
            for (Py_ssize_t i = 0; i < n; i++) Py_DECREF(values[i]);
            PyErr_Format(PyExc_TypeError, "%s is initialized already and immutable", type->tp_name);
        }
    }
    if (values != stack) PyMem_Free(values);
    if (!bound) return -1;
    finish_construction(obj);
    return 0;
}

static int
struct_init(PyObject *obj, PyObject *args, PyObject *kwargs)
{
    return init_instance(obj, args, kwargs, 0);
}

/* the value an update carries over, a new reference - an instance which was never
 * initialized has none, and one made of it would be missing them for good */
static inline PyObject *
carried_value(PyTypeObject *type, PyObject *value)
{
    if (value == NULL) {
        not_initialized(type);
        return NULL;
    }
    return Py_NewRef(value);
}

/* a new instance of the same class, with the values it is given */
static PyObject *
struct_replace(PyObject *self, PyObject *args, PyObject *kwargs)
{
    if (PyTuple_GET_SIZE(args) != 0) {
        PyErr_SetString(PyExc_TypeError, "__replace__ takes keyword arguments only");
        return NULL;
    }
    if (kwargs == NULL || PyDict_GET_SIZE(kwargs) == 0) return Py_NewRef(self);

    PyTypeObject *type = Py_TYPE(self);
    CompiledPlan *plan = plan_or_error(type);
    if (plan == NULL) return NULL;

    Py_ssize_t n = plan->count;
    PyObject *copy = type->tp_alloc(type, 0);
    if (copy == NULL) return NULL;
    PyObject **source = ITEMS(self);
    PyObject **target = ITEMS(copy);
    Py_ssize_t consumed = 0;
    int error = 0;

    for (Py_ssize_t i = 0; i < n; i++) {
        FieldPlan *field = &plan->fields[i];
        PyObject *value = given_value(kwargs, field, &consumed, plan, type, &error);
        if (error) goto fail;

        if (value == NULL) {
            /* an absent key carries the attribute over - a Missing value clears it */
            PyObject *carried = carried_value(type, ITEM_LOAD(source, i));
            if (carried == NULL) goto fail;
            ITEM_STORE(target, i, carried);
            continue;
        }

        PyObject *validated = validate_field(field, plan, value, 0);
        Py_DECREF(value);
        if (validated == NULL) {
            report_failure(plan->state, type, kwargs, field->name);
            goto fail;
        }
        ITEM_STORE(target, i, validated);
    }

    if (consumed != PyDict_GET_SIZE(kwargs)) {
        raise_key_error(plan->state, type, kwargs);
        goto fail;
    }
    finish_update(copy, self);
    return copy;

fail:
    Py_DECREF(copy);
    return NULL;
}

/*
 * Which keyword argument each attribute was given in, -1 for none - decided before any
 * value is looked at. 0 when the call is not one this handles: a keyword which is not
 * an attribute (or not spelled with the very string of its name), or one attribute
 * given twice. The keywords usually come in the order of the attributes, so that is
 * where each is looked for first.
 */
static int
match_keywords(CompiledPlan *plan, PyObject *kwnames, Py_ssize_t nkw, int *given)
{
    Py_ssize_t count = plan->count;
    for (Py_ssize_t i = 0; i < count; i++) given[i] = -1;
    for (Py_ssize_t k = 0; k < nkw; k++) {
        PyObject *key = PyTuple_GET_ITEM(kwnames, k);
        Py_ssize_t i = k;
        if (i >= count || (key != plan->fields[i].name && key != plan->fields[i].alias)) {
            for (i = 0; i < count; i++) {
                FieldPlan *field = &plan->fields[i];
                if (key == field->name || key == field->alias) break;
            }
            if (i == count) return 0;
        }
        if (given[i] >= 0) return 0;
        given[i] = (int)k;
    }
    return 1;
}

/* the keyword arguments as the dictionary the general path reads */
static PyObject *
keywords_dict(PyObject *const *values, PyObject *kwnames, Py_ssize_t nkw)
{
    if (nkw == 0) return NULL;
    PyObject *dict = PyDict_New();
    if (dict == NULL) return NULL;
    for (Py_ssize_t k = 0; k < nkw; k++) {
        if (PyDict_SetItem(dict, PyTuple_GET_ITEM(kwnames, k), values[k]) < 0) {
            Py_DECREF(dict);
            return NULL;
        }
    }
    return dict;
}

static PyObject *
struct_vectorcall(PyObject *callable, PyObject *const *args, size_t nargsf, PyObject *kwnames)
{
    PyTypeObject *type = (PyTypeObject *)callable;
    Py_ssize_t nargs = PyVectorcall_NARGS(nargsf);
    Py_ssize_t nkw = kwnames == NULL ? 0 : PyTuple_GET_SIZE(kwnames);
    int native = constructs_natively(type);
    CompiledPlan *plan = native && nkw <= FAST_MAX_FIELDS && nargs == 0 ? PLAN_OF(type) : NULL;
    int given[FAST_MAX_FIELDS];

    if (plan == NULL || plan->count > FAST_MAX_FIELDS || !match_keywords(plan, kwnames, nkw, given)) {
        /* the general path - the one which reports what is wrong with the call */
        PyObject *positional = PyTuple_New(nargs);
        if (positional == NULL) return NULL;
        for (Py_ssize_t i = 0; i < nargs; i++) PyTuple_SET_ITEM(positional, i, Py_NewRef(args[i]));
        PyObject *kwargs = keywords_dict(args + nargs, kwnames, nkw);
        if (kwargs == NULL && PyErr_Occurred()) {
            Py_DECREF(positional);
            return NULL;
        }
        PyObject *self;
        if (native) {
            self = struct_new(type, positional, kwargs);
            if (self != NULL && struct_init(self, positional, kwargs) < 0) Py_CLEAR(self);
        } else {
            /* the usual call of a class, through the constructor it declares */
            self = PyType_Type.tp_call(callable, positional, kwargs);
        }
        Py_DECREF(positional);
        Py_XDECREF(kwargs);
        return self;
    }

    PyObject *self = type->tp_alloc(type, 0);
    if (self == NULL) return NULL;
    PyObject **items = ITEMS(self);
    for (Py_ssize_t i = 0; i < plan->count; i++) {
        FieldPlan *field = &plan->fields[i];
        PyObject *validated = given[i] >= 0 ? validate_field(field, plan, args[nargs + given[i]], 0) : field_default(field);
        if (validated == NULL) {
            report_failure(plan->state, type, NULL, field->name);
            Py_DECREF(self);
            return NULL;
        }
        ITEM_STORE(items, i, validated);
    }
    finish_construction(self);
    return self;
}

/* how reading the entries of a dictionary as the values of an instance ended */
typedef enum {
    ENTRIES_FAILED = -1,  /* an error is set */
    ENTRIES_UNUSUAL,      /* a key which is not a plain str, or an attribute given twice - nothing was read */
    ENTRIES_READ,
} Entries;

/*
 * The values of the attributes as a dictionary gives them, each a new reference in `values`,
 * NULL for one which is not given - gathered in one walk, with the dictionary locked, so
 * nothing read later is what another thread, or the code validating the values, could have
 * changed. No code of the user runs here: only plain strings are looked up. A key which
 * is not an attribute is reported, before any of the values is validated - or left out
 * when `ignore_extra`.
 */
/* kept out of its caller - its frame is gone before the values are validated, which is
 * where a deeply nested document recurses */
static Py_NO_INLINE Entries
given_entries(ModuleState *state, PyTypeObject *type, CompiledPlan *plan, PyObject *entries, PyObject **values,
              int ignore_extra)
{
    Py_ssize_t n = plan->count;
    memset(values, 0, (size_t)n * sizeof(PyObject *));
    Entries result = ENTRIES_READ;
    /* what the dictionary holds is taken in one go, under its lock, and only then looked
     * up - a lookup in the plan may need a lock of its own, which would let go of the one
     * held, and the rest of the dictionary change under the loop. More entries than
     * attributes can't each name one - the general way tells which is wrong, unless the
     * ones which name none are left out, and room is made for all of them */
    Py_ssize_t capacity = n;
    if (ignore_extra && PyDict_GET_SIZE(entries) > n) capacity = PyDict_GET_SIZE(entries);
    PyObject *keys_stack[FAST_MAX_FIELDS];
    PyObject *taken_stack[FAST_MAX_FIELDS];
    PyObject **keys = capacity <= FAST_MAX_FIELDS ? keys_stack : PyMem_Malloc((size_t)capacity * 2 * sizeof(PyObject *));
    if (keys == NULL) {
        PyErr_NoMemory();
        return ENTRIES_FAILED;
    }
    PyObject **taken = capacity <= FAST_MAX_FIELDS ? taken_stack : keys + capacity;
    Py_ssize_t count = 0;
    PyObject *key;
    PyObject *value;
    Py_ssize_t position = 0;
    Py_BEGIN_CRITICAL_SECTION(entries);
    if (PyDict_GET_SIZE(entries) > capacity) {  /* it grew since - or has more than the attributes */
        result = ENTRIES_UNUSUAL;
    } else {
        while (PyDict_Next(entries, &position, &key, &value)) {
            if (!PyUnicode_CheckExact(key)) {
                result = ENTRIES_UNUSUAL;
                break;
            }
            keys[count] = Py_NewRef(key);
            taken[count++] = Py_NewRef(value);
        }
    }
    Py_END_CRITICAL_SECTION();

    PyObject *unknown = NULL;
    Py_ssize_t at = 0;  /* the keys usually come in the order of the attributes */
    for (; at < count && result == ENTRIES_READ; at++) {
        key = keys[at];
        Py_ssize_t index = at < n && (key == plan->fields[at].name || key == plan->fields[at].alias)
            ? at : field_for_key(plan, key);
        if (index < 0) {
            if (ignore_extra) continue;
            unknown = Py_NewRef(key);
            break;
        }
        if (values[index] != NULL) {
            result = ENTRIES_UNUSUAL;
            break;
        }
        values[index] = taken[at];
        taken[at] = NULL;
    }
    for (Py_ssize_t i = 0; i < count; i++) {
        Py_DECREF(keys[i]);
        Py_XDECREF(taken[i]);
    }
    if (keys != keys_stack) PyMem_Free(keys);
    if (unknown != NULL) {
        PyObject *r = PyObject_CallFunctionObjArgs(state->unexpected, (PyObject *)type, unknown, NULL);
        Py_XDECREF(r);
        Py_DECREF(unknown);
        if (r != NULL) PyErr_SetString(PyExc_TypeError, "unexpected attributes");  /* it is documented to raise */
        result = ENTRIES_FAILED;
    }
    if (result != ENTRIES_READ) {
        for (Py_ssize_t i = 0; i < n; i++) Py_CLEAR(values[i]);
    }
    return result;
}

/* an instance of a class constructed here from the entries of a dictionary - NULL without
 * an error for entries read the general way, which tells what is unusual about them */
static PyObject *
instance_from_entries(ModuleState *state, PyTypeObject *type, CompiledPlan *plan, PyObject *entries, int ignore_extra)
{
    Py_ssize_t n = plan->count;
    PyObject *stack[FAST_MAX_FIELDS];
    PyObject **values = n <= FAST_MAX_FIELDS ? stack : PyMem_Malloc((size_t)n * sizeof(PyObject *));
    if (values == NULL) return PyErr_NoMemory();
    PyObject *self = NULL;
    if (given_entries(state, type, plan, entries, values, ignore_extra) != ENTRIES_READ) goto done;

    for (Py_ssize_t i = 0; i < n; i++) {
        FieldPlan *field = &plan->fields[i];
        PyObject *validated = values[i] != NULL ? validate_field(field, plan, values[i], ignore_extra) : field_default(field);
        if (validated == NULL) {
            report_failure(state, type, NULL, field->name);
            for (Py_ssize_t k = 0; k < n; k++) Py_XDECREF(values[k]);
            goto done;
        }
        Py_XSETREF(values[i], validated);
    }
    self = type->tp_alloc(type, 0);
    if (self == NULL) {
        for (Py_ssize_t k = 0; k < n; k++) Py_DECREF(values[k]);
        goto done;
    }
    for (Py_ssize_t i = 0; i < n; i++) ITEM_STORE(ITEMS(self), i, values[i]);
    finish_construction(self);

done:
    if (values != stack) PyMem_Free(values);
    return self;
}

/* whether a mapping is a dictionary whose entries are what it gives - a subclass may give
 * something else through what it overrides */
static inline int
reads_as_entries(ModuleState *state, PyObject *mapping)
{
    return PyDict_CheckExact(mapping) || PyFrozenDict_CheckExact(mapping) || Py_IS_TYPE(mapping, (PyTypeObject *)state->map);
}

/*
 * An instance built from the items of a mapping. The entries of a dictionary are read as
 * they are when the class is constructed here; anything else - another mapping, unusual
 * keys, a class constructing itself - goes through a private copy of the mapping, with a
 * key which is not an attribute reported first, before any of the values is validated.
 * With `ignore_extra` such keys are left out of the copy instead, so a class constructing
 * itself is not given them either.
 */
static PyObject *
instance_from_mapping(ModuleState *state, PyObject *cls, PyObject *mapping, int ignore_extra)
{
    PyTypeObject *type = (PyTypeObject *)cls;
    CompiledPlan *plan = PLAN_OF(type);

    if (plan != NULL && constructs_natively(type) && reads_as_entries(state, mapping)) {
        PyObject *self = instance_from_entries(state, type, plan, mapping, ignore_extra);
        if (self != NULL || PyErr_Occurred()) return self;
    }

    /* a snapshot - validators run user code, which could change the caller's dictionary
     * between the fields read from it. a frozendict too, the calls below read a dictionary */
    PyObject *kwargs;
    if (PyDict_CheckExact(mapping)) {
        kwargs = PyDict_Copy(mapping);
        if (kwargs == NULL) return NULL;
    } else {
        kwargs = PyDict_New();
        if (kwargs == NULL || PyDict_Update(kwargs, mapping) < 0) {
            Py_XDECREF(kwargs);
            return NULL;
        }
    }

    if (plan != NULL) {
        PyObject *unknown = NULL;  /* the first key which is not an attribute */
        PyObject *kept = ignore_extra ? PyDict_New() : NULL;  /* the entries which are attributes */
        int failed = ignore_extra && kept == NULL;
        PyObject *key;
        PyObject *value;
        Py_ssize_t position = 0;
        while (!failed && PyDict_Next(kwargs, &position, &key, &value)) {
            PyObject *index;
            int known = PyDict_GetItemRef(plan->keys, key, &index);
            if (known < 0) {
                failed = 1;
                break;
            }
            if (!known) {
                if (ignore_extra) continue;
                unknown = Py_NewRef(key);
                break;
            }
            Py_DECREF(index);
            if (kept != NULL && PyDict_SetItem(kept, key, value) < 0) failed = 1;
        }
        if (failed) {
            Py_XDECREF(kept);
            Py_DECREF(kwargs);
            return NULL;
        }
        if (kept != NULL) Py_SETREF(kwargs, kept);
        if (unknown != NULL) {
            PyObject *r = PyObject_CallFunctionObjArgs(state->unexpected, cls, unknown, NULL);
            Py_XDECREF(r);
            Py_DECREF(unknown);
            Py_DECREF(kwargs);
            if (r != NULL) PyErr_SetString(PyExc_TypeError, "unexpected attributes");  /* it is documented to raise */
            return NULL;
        }
    }

    PyObject *empty = PyTuple_New(0);
    PyObject *self = NULL;
    if (empty == NULL) {
        /* nothing to build with */
    } else if (!constructs_natively(type)) {
        /* the class takes over its construction - what it makes of the keys is its own */
        self = PyObject_Call(cls, empty, kwargs);
    } else {
        self = struct_new(type, empty, kwargs);
        if (self != NULL && init_instance(self, empty, kwargs, ignore_extra) < 0) Py_CLEAR(self);
    }
    Py_XDECREF(empty);
    Py_DECREF(kwargs);
    return self;
}

/* the instance of a class as it is, an instance built from a mapping, or an error */
static PyObject *
struct_validate_value(ModuleState *state, PyObject *cls, PyObject *value, int ignore_extra)
{
    if (Py_IS_TYPE(value, (PyTypeObject *)cls)) return Py_NewRef(value);  /* what isinstance tells first */
    /* a dictionary is never an instance - the layout check refuses a dictionary base - and
     * it is the usual input, so the check of the class, a call into Python, is skipped */
    if (PyAnyDict_Check(value)) return instance_from_mapping(state, cls, value, ignore_extra);

    int matching = PyObject_IsInstance(value, cls);
    if (matching < 0) return NULL;
    if (matching) return Py_NewRef(value);

    int mapping = PyObject_IsInstance(value, state->mapping);
    if (mapping < 0) return NULL;
    if (mapping) return instance_from_mapping(state, cls, value, ignore_extra);

    return type_error_of(cls, value);
}

/* validate(value) - the classmethod of it */
static PyObject *
struct_validate(PyObject *cls, PyObject *value)
{
    CompiledPlan *plan = plan_or_error((PyTypeObject *)cls);
    if (plan == NULL) return NULL;
    return struct_validate_value(plan->state, cls, value, 0);
}

/* validate_instance(cls, value, ignore_extra) - cls.validate(value) of a class validating the usual way,
 * leaving out the keys which are not attributes where it is told to */
static PyObject *
validate_instance_native(PyObject *mod, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 3) {
        PyErr_SetString(PyExc_TypeError, "validate_instance expects a class, a value and ignore_extra");
        return NULL;
    }
    ModuleState *state = module_state(mod);
    PyObject *cls = args[0];
    if (!PyType_Check(cls) || !PyType_IsSubtype((PyTypeObject *)cls, state->struct_type)) {
        PyErr_SetString(PyExc_TypeError, "validate_instance expects a Struct class");
        return NULL;
    }
    if (plan_or_error((PyTypeObject *)cls) == NULL) return NULL;
    int ignore_extra = PyObject_IsTrue(args[2]);
    if (ignore_extra < 0) return NULL;
    return struct_validate_value(state, cls, args[1], ignore_extra);
}

/* __replace__(**values) without a dictionary of the values for the usual call */
static PyObject *
struct_replace_fast(PyObject *self, PyObject *const *args, Py_ssize_t nargs, PyObject *kwnames)
{
    Py_ssize_t nkw = kwnames == NULL ? 0 : PyTuple_GET_SIZE(kwnames);
    if (nargs == 0 && nkw == 0) return Py_NewRef(self);

    PyTypeObject *type = Py_TYPE(self);
    CompiledPlan *plan = nkw <= FAST_MAX_FIELDS && nargs == 0 ? PLAN_OF(type) : NULL;
    int given[FAST_MAX_FIELDS];
    if (plan == NULL || plan->count > FAST_MAX_FIELDS || !match_keywords(plan, kwnames, nkw, given)) {
        PyObject *positional = PyTuple_New(nargs);
        if (positional == NULL) return NULL;
        for (Py_ssize_t i = 0; i < nargs; i++) PyTuple_SET_ITEM(positional, i, Py_NewRef(args[i]));
        PyObject *kwargs = keywords_dict(args + nargs, kwnames, nkw);
        if (kwargs == NULL && PyErr_Occurred()) {
            Py_DECREF(positional);
            return NULL;
        }
        PyObject *result = struct_replace(self, positional, kwargs);
        Py_DECREF(positional);
        Py_XDECREF(kwargs);
        return result;
    }

    PyObject *copy = type->tp_alloc(type, 0);
    if (copy == NULL) return NULL;
    PyObject **source = ITEMS(self);
    PyObject **target = ITEMS(copy);
    for (Py_ssize_t i = 0; i < plan->count; i++) {
        FieldPlan *field = &plan->fields[i];
        if (given[i] < 0) {
            /* an absent key carries the attribute over - a Missing value clears it */
            PyObject *carried = carried_value(type, ITEM_LOAD(source, i));
            if (carried == NULL) {
                Py_DECREF(copy);
                return NULL;
            }
            ITEM_STORE(target, i, carried);
            continue;
        }
        PyObject *validated = validate_field(field, plan, args[nargs + given[i]], 0);
        if (validated == NULL) {
            report_failure(plan->state, type, NULL, field->name);
            Py_DECREF(copy);
            return NULL;
        }
        ITEM_STORE(target, i, validated);
    }
    finish_update(copy, self);
    return copy;
}

/* values which are their own deep copy - what `copy` treats as atomic, and what can't change */
static inline int
is_atomic(ModuleState *state, PyObject *value)
{
    return value == Py_None || value == state->missing || PyUnicode_CheckExact(value) || PyLong_CheckExact(value)
        || PyFloat_CheckExact(value) || PyBool_Check(value) || PyBytes_CheckExact(value)
        || Py_IS_TYPE(value, (PyTypeObject *)state->map)
        || Py_IS_TYPE(value, (PyTypeObject *)state->meta) || PyType_Check(value)
        || Py_IS_TYPE(value, (PyTypeObject *)state->uuid) || Py_IS_TYPE(value, (PyTypeObject *)state->datetime)
        || Py_IS_TYPE(value, (PyTypeObject *)state->date) || Py_IS_TYPE(value, (PyTypeObject *)state->time)
        || Py_IS_TYPE(value, (PyTypeObject *)state->timedelta);
}

static PyObject *deep_copy(ModuleState *state, PyObject *value, PyObject *memo);
static PyObject *struct_deep_copy(ModuleState *state, PyObject *self, PyObject *memo);

/* what the memo holds for a value, a new reference - NULL without an error for nothing */
static PyObject *
memo_lookup(PyObject *memo, PyObject *value)
{
    PyObject *key = PyLong_FromVoidPtr(value);
    if (key == NULL) return NULL;
    PyObject *found;
    int r = PyDict_GetItemRef(memo, key, &found);
    Py_DECREF(key);
    return r > 0 ? found : NULL;
}

static int
memo_store(PyObject *memo, PyObject *value, PyObject *copy)
{
    PyObject *key = PyLong_FromVoidPtr(value);
    if (key == NULL) return -1;
    int r = PyDict_SetItem(memo, key, copy);
    Py_DECREF(key);
    return r;
}

/* the deep copy of a tuple, the way `copy` makes it - the tuple itself when nothing in it changes */
static PyObject *
tuple_deep_copy(ModuleState *state, PyObject *value, PyObject *memo)
{
    Py_ssize_t n = PyTuple_GET_SIZE(value);
    PyObject *copied = untracked_tuple(n);
    if (copied == NULL) return NULL;
    int same = 1;
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *element = PyTuple_GET_ITEM(value, i);
        PyObject *element_copy = deep_copy(state, element, memo);
        if (element_copy == NULL) {
            Py_DECREF(copied);
            return NULL;
        }
        if (element_copy != element) same = 0;
        PyTuple_SET_ITEM(copied, i, element_copy);
    }
    /* copying the elements may have entered the tuple itself, through one referring back to it */
    PyObject *entered = memo_lookup(memo, value);
    if (entered != NULL) {
        Py_DECREF(copied);
        return entered;
    }
    if (PyErr_Occurred()) {
        Py_DECREF(copied);
        return NULL;
    }
    if (same) {
        Py_DECREF(copied);
        return Py_NewRef(value);
    }
    track_whole(copied);
    if (memo_store(memo, value, copied) < 0) {
        Py_DECREF(copied);
        return NULL;
    }
    return copied;
}

/* whether a frozenset is its own deep copy - holding nothing but atomic values, as a set
 * of anything else is copied with what it holds - 1, 0, or -1 with an error set */
static int
frozenset_is_atomic(ModuleState *state, PyObject *value)
{
    PyObject *iterator = PyObject_GetIter(value);
    if (iterator == NULL) return -1;
    PyObject *item;
    int atomic = 1;
    while (atomic && (item = PyIter_Next(iterator)) != NULL) {
        atomic = is_atomic(state, item);
        Py_DECREF(item);
    }
    Py_DECREF(iterator);
    return PyErr_Occurred() ? -1 : atomic;
}

/* the deep copy of a value - natively for what is atomic, a tuple or an instance copied the
 * native way, through `copy.deepcopy` for anything else */
static PyObject *
deep_copy(ModuleState *state, PyObject *value, PyObject *memo)
{
    if (is_atomic(state, value)) return Py_NewRef(value);
    if (PyFrozenSet_CheckExact(value)) {
        int atomic = frozenset_is_atomic(state, value);
        if (atomic < 0) return NULL;
        if (atomic) return Py_NewRef(value);
    } else if (PyTuple_CheckExact(value) || (is_struct(state, value) && PLAN_OF(Py_TYPE(value))->native_copy)) {
        PyObject *found = memo_lookup(memo, value);
        if (found != NULL) return found;
        if (PyErr_Occurred()) return NULL;
        if (Py_EnterRecursiveCall(" while copying a State")) return NULL;
        PyObject *copied = PyTuple_CheckExact(value) ? tuple_deep_copy(state, value, memo)
                                                     : struct_deep_copy(state, value, memo);
        Py_LeaveRecursiveCall();
        return copied;
    }
    return PyObject_CallFunctionObjArgs(state->deepcopy, value, memo, NULL);
}

/*
 * The values are copied first, and the copy built from them only then - nothing ever sees
 * an instance with some of its values missing, which the code copying them could keep.
 * A value referring back to the instance copies it while its own copy is made, the way a
 * tuple is copied: the copy made there, complete, is entered into the memo, and is the
 * one returned.
 */
static PyObject *
struct_deep_copy(ModuleState *state, PyObject *self, PyObject *memo)
{
    PyTypeObject *type = Py_TYPE(self);
    Py_ssize_t n = ITEM_COUNT(self);
    PyObject *stack[FAST_MAX_FIELDS];
    PyObject **values = n <= FAST_MAX_FIELDS ? stack : PyMem_Malloc((size_t)n * sizeof(PyObject *));
    if (values == NULL) return PyErr_NoMemory();
    PyObject *result = NULL;
    Py_ssize_t copied = 0;
    for (; copied < n; copied++) {
        PyObject *value = ITEM_LOAD(ITEMS(self), copied);
        if (value == NULL) {  /* a copy of it would hold what was not bound, for good */
            not_initialized(type);
            goto done;
        }
        values[copied] = deep_copy(state, value, memo);
        if (values[copied] == NULL) goto done;
    }

    result = memo_lookup(memo, self);  /* entered while its values were copied */
    if (result != NULL || PyErr_Occurred()) goto done;
    result = type->tp_alloc(type, 0);
    if (result == NULL) goto done;
    for (Py_ssize_t i = 0; i < n; i++) ITEM_STORE(ITEMS(result), i, values[i]);
    copied = 0;  /* the copy holds them now */
    finish_construction(result);
    if (memo_store(memo, self, result) < 0) Py_CLEAR(result);

done:
    for (Py_ssize_t i = 0; i < copied; i++) Py_XDECREF(values[i]);
    if (values != stack) PyMem_Free(values);
    return result;
}

/* __deepcopy__(memo) */
static PyObject *
struct_deepcopy(PyObject *self, PyObject *memo)
{
    CompiledPlan *plan = plan_or_error(Py_TYPE(self));
    if (plan == NULL) return NULL;
    PyObject *own_memo = NULL;
    if (memo == Py_None) {
        own_memo = PyDict_New();
        if (own_memo == NULL) return NULL;
        memo = own_memo;
    } else if (!PyDict_Check(memo)) {
        PyErr_SetString(PyExc_TypeError, "__deepcopy__ expects a memo dictionary");
        return NULL;
    }
    PyObject *copy = struct_deep_copy(plan->state, self, memo);
    Py_XDECREF(own_memo);
    return copy;
}
