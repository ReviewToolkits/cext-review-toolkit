#include <Python.h>

/* The result of GetAttrString is used without a NULL check. */
static PyObject *
buggy_missing_null_check(PyObject *self, PyObject *args)
{
    PyObject *size = PyObject_GetAttrString(self, "size");  /* expect: missing_null_check var=size */
    Py_DECREF(size);
    Py_RETURN_NONE;
}

/* Same function that checks first. */
static PyObject *
fixed_missing_null_check(PyObject *self, PyObject *args)
{
    PyObject *size = PyObject_GetAttrString(self, "size");
    if (size == NULL)
        return NULL;
    Py_DECREF(size);
    Py_RETURN_NONE;
}

/* The argument parsing result is ignored. */
static PyObject *
buggy_unchecked_parse(PyObject *self, PyObject *args)
{
    int x;
    PyArg_ParseTuple(args, "i", &x);  /* expect: unchecked_pyarg_parse */
    return PyLong_FromLong(x);
}

/* Same function that checks the result. */
static PyObject *
fixed_unchecked_parse(PyObject *self, PyObject *args)
{
    int x;
    if (!PyArg_ParseTuple(args, "i", &x))
        return NULL;
    return PyLong_FromLong(x);
}
