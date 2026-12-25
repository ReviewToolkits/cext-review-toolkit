#include <Python.h>

/* Returns NULL with no exception set. */
static PyObject *
buggy_no_exception(PyObject *self, PyObject *args)
{
    long n = PyLong_AsLong(args);
    if (n == 0) {
        return NULL;  /* expect: return_without_exception */
    }
    return PyLong_FromLong(n);
}

/* Same function that sets an exception first. */
static PyObject *
fixed_no_exception(PyObject *self, PyObject *args)
{
    long n = PyLong_AsLong(args);
    if (n == 0) {
        PyErr_SetString(PyExc_ValueError, "n must not be zero");
        return NULL;
    }
    return PyLong_FromLong(n);
}

/* The exception is set on one branch only; the second branch returns NULL bare. */
static PyObject *
buggy_exception_on_one_branch(PyObject *self, PyObject *args)
{
    long n = PyLong_AsLong(args);
    if (n == 1) {
        PyErr_SetString(PyExc_ValueError, "n must not be one");
        return NULL;
    }
    if (n == 2) {
        return NULL;  /* expect: return_without_exception */
    }
    return PyLong_FromLong(n);
}

/* PyIter_Next returns NULL without an exception when the iterator is
   exhausted, and this function returns that NULL to its caller. */
static PyObject *
buggy_iterator_exhausted(PyObject *self, PyObject *iterator)
{
    PyObject *item = PyIter_Next(iterator);
    if (item == NULL) {
        return NULL;  /* expect: return_without_exception */
    }
    return item;
}

/* A failed PyArg_ParseTuple has already set an exception. */
static PyObject *
correct_parse_failure(PyObject *self, PyObject *args)
{
    int x;
    if (!PyArg_ParseTuple(args, "i", &x))
        return NULL;
    return PyLong_FromLong(x);
}

/* A failed PyList_Append has already set an exception. */
static PyObject *
correct_append_failure(PyObject *self, PyObject *args)
{
    PyObject *list = PyList_New(0);
    if (list == NULL)
        return NULL;
    if (PyList_Append(list, Py_None) < 0) {
        Py_DECREF(list);
        return NULL;
    }
    return list;
}

/* A tp_iternext slot returns NULL without an exception to end the iteration. */
static PyObject *
correct_iternext(PyObject *self)
{
    return NULL;
}

static PyTypeObject CounterType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "benchmark.Counter",
    .tp_iternext = correct_iternext,
};

/* PyDict_GetItem returns NULL without an exception when the key is missing. */
static PyObject *
buggy_missing_key(PyObject *self, PyObject *args)
{
    PyObject *mapping, *key;
    if (!PyArg_ParseTuple(args, "OO", &mapping, &key))
        return NULL;
    PyObject *value = PyDict_GetItem(mapping, key);
    if (value == NULL) {
        return NULL;  /* expect: return_without_exception */
    }
    Py_INCREF(value);
    return value;
}

/* A missing key is not an error for PyDict_GetItemRef: it returns 0 and sets
   no exception. Only a negative result comes with an exception. */
static PyObject *
buggy_item_ref_missing(PyObject *self, PyObject *args)
{
    PyObject *mapping, *key, *value;
    if (!PyArg_ParseTuple(args, "OO", &mapping, &key))
        return NULL;
    int found = PyDict_GetItemRef(mapping, key, &value);
    if (found < 0)
        return NULL;
    if (found == 0) {
        return NULL;  /* expect: return_without_exception */
    }
    return value;
}

/* The last assignment to the variable is a lookup that fails silently. */
static PyObject *
buggy_reassigned_to_silent_lookup(PyObject *self, PyObject *args)
{
    PyObject *mapping, *key;
    if (!PyArg_ParseTuple(args, "OO", &mapping, &key))
        return NULL;
    PyObject *item = PyObject_GetItem(mapping, key);
    Py_XDECREF(item);
    item = PyDict_GetItem(mapping, key);
    if (item == NULL) {
        return NULL;  /* expect: return_without_exception */
    }
    Py_INCREF(item);
    return item;
}

/* A failed PyObject_GetIter has already set an exception. */
static PyObject *
correct_get_iter_failure(PyObject *self, PyObject *iterable)
{
    PyObject *it = PyObject_GetIter(iterable);
    if (it == NULL)
        return NULL;
    return it;
}

/* A negative result from PyObject_RichCompareBool comes with an exception. */
static PyObject *
correct_compare_failure(PyObject *self, PyObject *args)
{
    PyObject *a, *b;
    if (!PyArg_ParseTuple(args, "OO", &a, &b))
        return NULL;
    int equal = PyObject_RichCompareBool(a, b, Py_EQ);
    if (equal < 0)
        return NULL;
    return PyBool_FromLong(equal);
}

/* PyErr_Occurred() is true on this path, so an exception is pending. */
static PyObject *
correct_pending_exception(PyObject *self, PyObject *args)
{
    long n = PyLong_AsLong(args);
    if (n == -1 && PyErr_Occurred())
        return NULL;
    return PyLong_FromLong(n);
}

/* The same test negated: NULL is returned when no exception is pending. */
static PyObject *
buggy_no_pending_exception(PyObject *self, PyObject *args)
{
    long n = PyLong_AsLong(args);
    if (!PyErr_Occurred()) {
        return NULL;  /* expect: return_without_exception */
    }
    return PyLong_FromLong(n);
}

/* A call nested in the arguments does not take over the variable: `list`
   comes from PyList_New, not from Py_SIZE. */
static PyObject *
correct_nested_call_argument(PyObject *self, PyObject *seq)
{
    PyObject *list = PyList_New(Py_SIZE(seq));
    if (list == NULL) {
        return NULL;
    }
    return list;
}

/* -1 is a valid result of PyLong_AsLong, so `< 0` is a value check and says
   nothing about a pending exception. */
static PyObject *
buggy_value_check(PyObject *self, PyObject *arg)
{
    long n = PyLong_AsLong(arg);
    if (n < 0) {
        return NULL;  /* expect: return_without_exception */
    }
    return PyLong_FromLong(n);
}

/* The `< 0` is on n, not on the call, so it proves nothing. */
static PyObject *
buggy_test_on_other_operand(PyObject *self, PyObject *o, long n)
{
    if (PyObject_Size(o) > 5 && n < 0) {
        return NULL;  /* expect: return_without_exception */
    }
    Py_RETURN_NONE;
}

/* The return is in the else branch, where the call succeeded. */
static PyObject *
buggy_else_branch(PyObject *self, PyObject *o)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        Py_RETURN_NONE;
    }
    else {
        return NULL;  /* expect: return_without_exception */
    }
}

/* A tp_iternext function installed through a type spec may return NULL
   without an exception to end the iteration. */
static PyObject *
correct_spec_iternext(PyObject *self)
{
    return NULL;
}

static PyType_Slot spec_slots[] = {
    {Py_tp_iternext, correct_spec_iternext},
    {0, NULL},
};

static PyType_Spec spec = {
    .name = "benchmark.SpecIterator",
    .flags = Py_TPFLAGS_DEFAULT,
    .slots = spec_slots,
};

#define UNLIKELY(x) __builtin_expect(!!(x), 0)

/* A hinted test, a test on an outer if and a `!= 0` test all show that an
   exception is set. */
static PyObject *
correct_hinted_test(PyObject *self, PyObject *list)
{
    if (UNLIKELY(PyList_Append(list, Py_None) < 0)) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
correct_outer_if(PyObject *self, PyObject *o)
{
    PyObject *item = PyObject_GetItem(o, o);
    if (item == NULL) {
        for (int i = 0; i < 3; i++) {
            if (i == 2) {
                return NULL;
            }
        }
    }
    return item;
}

static PyObject *
correct_not_equal_zero(PyObject *self, PyObject *dict)
{
    if (PyDict_SetItem(dict, dict, dict) != 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

/* A call used as a designated initializer or an array element, tested later. */
struct benchmark_state {
    PyObject *set;
    int error;
};

static int
correct_designated_initializer(PyObject *module)
{
    struct benchmark_state state = {
        .set = PyFrozenSet_New(NULL),
        .error = 0,
    };
    if (state.set == NULL) {
        return -1;
    }
    Py_DECREF(state.set);
    return 0;
}

static PyObject *
correct_array_initializer(PyObject *self, PyObject *arg)
{
    PyObject *args[] = {NULL, PyLong_FromLong(3)};
    if (args[1] == NULL) {
        return NULL;
    }
    return args[1];
}

/* The shape of sre.c compile_template: an outer check proves the exception
   and the inner else returns. */
static PyObject *
correct_outer_check_inner_else(PyObject *self, PyObject *func, int flag)
{
    PyObject *result = PyObject_CallNoArgs(func);
    if (result == NULL) {
        if (PyErr_ExceptionMatches(PyExc_TypeError)) {
            if (flag) {
                return NULL;
            }
            else {
                return NULL;
            }
        }
    }
    return result;
}
