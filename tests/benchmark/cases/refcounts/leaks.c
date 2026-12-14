#include <Python.h>

/* A new reference is leaked on an error path. */
static PyObject *
buggy_leak_on_error(PyObject *self, PyObject *args)
{
    PyObject *first = PyList_New(0);
    if (first == NULL)
        return NULL;
    PyObject *second = PyDict_New();
    if (second == NULL) {
        return NULL;  /* expect: potential_leak_on_error var=first */
    }
    Py_DECREF(first);
    Py_DECREF(second);
    Py_RETURN_NONE;
}

/* Same function with the missing cleanup added. */
static PyObject *
fixed_leak_on_error(PyObject *self, PyObject *args)
{
    PyObject *first = PyList_New(0);
    if (first == NULL)
        return NULL;
    PyObject *second = PyDict_New();
    if (second == NULL) {
        Py_DECREF(first);
        return NULL;
    }
    Py_DECREF(first);
    Py_DECREF(second);
    Py_RETURN_NONE;
}

/* A new reference that is never released or returned. */
static PyObject *
buggy_never_released(PyObject *self, PyObject *args)
{
    PyObject *tmp = PyLong_FromLong(1);  /* expect: potential_leak var=tmp */
    if (tmp == NULL)
        return NULL;
    Py_RETURN_NONE;
}

/* The new reference is returned to the caller. */
static PyObject *
correct_returned(PyObject *self, PyObject *args)
{
    PyObject *result = PyList_New(0);
    if (result == NULL)
        return NULL;
    return result;
}

/* Every path releases what it owns. */
static PyObject *
correct_cleanup(PyObject *self, PyObject *args)
{
    PyObject *result = PyList_New(0);
    if (result == NULL)
        return NULL;

    PyObject *item = PyLong_FromLong(42);
    if (item == NULL) {
        Py_DECREF(result);
        return NULL;
    }

    if (PyList_Append(result, item) < 0) {
        Py_DECREF(item);
        Py_DECREF(result);
        return NULL;
    }
    Py_DECREF(item);
    return result;
}
