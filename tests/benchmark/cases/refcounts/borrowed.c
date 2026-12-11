#include <Python.h>

/* The callback can run arbitrary code that removes the borrowed item. */
static PyObject *
buggy_borrowed_across_call(PyObject *self, PyObject *args)
{
    PyObject *list, *callback;
    if (!PyArg_ParseTuple(args, "OO", &list, &callback))
        return NULL;
    PyObject *item = PyList_GetItem(list, 0);  /* expect: borrowed_ref_across_call var=item */
    PyObject *res = PyObject_CallNoArgs(callback);
    if (res == NULL)
        return NULL;
    Py_DECREF(res);
    return PyObject_Repr(item);
}

/* Same function holding its own reference across the call. */
static PyObject *
fixed_borrowed_across_call(PyObject *self, PyObject *args)
{
    PyObject *list, *callback;
    if (!PyArg_ParseTuple(args, "OO", &list, &callback))
        return NULL;
    PyObject *item = PyList_GetItem(list, 0);
    if (item == NULL)
        return NULL;
    Py_INCREF(item);
    PyObject *res = PyObject_CallNoArgs(callback);
    if (res == NULL) {
        Py_DECREF(item);
        return NULL;
    }
    Py_DECREF(res);
    PyObject *text = PyObject_Repr(item);
    Py_DECREF(item);
    return text;
}

/* The borrowed item is used before anything can run Python code. */
static PyObject *
correct_borrowed_used_at_once(PyObject *self, PyObject *args)
{
    PyObject *list;
    if (!PyArg_ParseTuple(args, "O", &list))
        return NULL;
    PyObject *item = PyList_GetItem(list, 0);
    if (item == NULL)
        return NULL;
    return PyObject_Repr(item);
}
