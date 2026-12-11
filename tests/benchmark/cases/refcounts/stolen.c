#include <Python.h>

/* PyList_SetItem stole the reference, so the DECREF after it is an over-release. */
static PyObject *
buggy_decref_after_steal(PyObject *self, PyObject *args)
{
    PyObject *list = PyList_New(1);
    if (list == NULL)
        return NULL;
    PyObject *item = PyLong_FromLong(42);
    if (item == NULL) {
        Py_DECREF(list);
        return NULL;
    }
    PyList_SetItem(list, 0, item);
    Py_DECREF(item);  /* expect: stolen_ref_not_nulled var=item */
    return list;
}

/* PyList_SetItem steals the reference even when it fails. */
static PyObject *
buggy_double_free_on_error(PyObject *self, PyObject *args)
{
    PyObject *list = PyList_New(1);
    if (list == NULL)
        return NULL;
    PyObject *item = PyLong_FromLong(42);
    if (item == NULL) {
        Py_DECREF(list);
        return NULL;
    }
    if (PyList_SetItem(list, 0, item) < 0) {  /* expect: stolen_ref_double_free var=item */
        Py_DECREF(item);  /* expect: stolen_ref_not_nulled var=item */
        Py_DECREF(list);
        return NULL;
    }
    return list;
}

/* Same function that leaves the stolen item alone. */
static PyObject *
fixed_double_free_on_error(PyObject *self, PyObject *args)
{
    PyObject *list = PyList_New(1);
    if (list == NULL)
        return NULL;
    PyObject *item = PyLong_FromLong(42);
    if (item == NULL) {
        Py_DECREF(list);
        return NULL;
    }
    if (PyList_SetItem(list, 0, item) < 0) {
        Py_DECREF(list);
        return NULL;
    }
    return list;
}

/* The stolen item is not touched again. */
static PyObject *
correct_steal(PyObject *self, PyObject *args)
{
    PyObject *list = PyList_New(1);
    if (list == NULL)
        return NULL;
    PyObject *item = PyLong_FromLong(42);
    if (item == NULL) {
        Py_DECREF(list);
        return NULL;
    }
    PyList_SetItem(list, 0, item);
    return list;
}
