#include <Python.h>

/* The PyMem_Malloc result is written to without a NULL check. */
static PyObject *
buggy_unchecked_alloc(PyObject *self, PyObject *args)
{
    char *buf = PyMem_Malloc(64);  /* expect: unchecked_alloc var=buf */
    buf[0] = 0;
    PyMem_Free(buf);
    Py_RETURN_NONE;
}

/* Same function that checks the allocation. */
static PyObject *
fixed_unchecked_alloc(PyObject *self, PyObject *args)
{
    char *buf = PyMem_Malloc(64);
    if (buf == NULL)
        return PyErr_NoMemory();
    buf[0] = 0;
    PyMem_Free(buf);
    Py_RETURN_NONE;
}

/* The object is dereferenced before it is compared with NULL. */
static PyObject *
buggy_deref_before_check(PyObject *self, PyObject *args)
{
    PyObject *obj = PyObject_GetAttrString(self, "value");
    PyTypeObject *type = obj->ob_type;  /* expect: deref_before_check var=obj */
    if (obj == NULL)
        return NULL;
    Py_DECREF(obj);
    return PyLong_FromVoidPtr(type);
}

/* Same function that compares with NULL first. */
static PyObject *
fixed_deref_before_check(PyObject *self, PyObject *args)
{
    PyObject *obj = PyObject_GetAttrString(self, "value");
    if (obj == NULL)
        return NULL;
    PyTypeObject *type = obj->ob_type;
    Py_DECREF(obj);
    return PyLong_FromVoidPtr(type);
}

/* PyBytes_AS_STRING reads through a pointer that may be NULL. */
static PyObject *
buggy_deref_macro(PyObject *self, PyObject *args)
{
    PyObject *data = PyBytes_FromString("abc");
    const char *s = PyBytes_AS_STRING(data);  /* expect: deref_macro_on_unchecked var=data */
    PyObject *result = PyUnicode_FromString(s);
    Py_DECREF(data);
    return result;
}

/* Same function that checks the object first. */
static PyObject *
fixed_deref_macro(PyObject *self, PyObject *args)
{
    PyObject *data = PyBytes_FromString("abc");
    if (data == NULL)
        return NULL;
    const char *s = PyBytes_AS_STRING(data);
    PyObject *result = PyUnicode_FromString(s);
    Py_DECREF(data);
    return result;
}
