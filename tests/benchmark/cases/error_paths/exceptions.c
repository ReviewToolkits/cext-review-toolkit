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
