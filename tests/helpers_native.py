"""What the loaded product code can call natively, read from its code objects and attributes (not from the
text of its files). Used by the EAC checks of test_live_client, test_hotkeys and test_sheet_focus."""


def native_calls(module):
    """The names of SendInput, keybd_event and AttachThreadInput that the code of `module` (its functions, classes and
    their nested code) or its attributes refer to."""
    import inspect
    import types
    banned = {"SendInput", "keybd_event", "AttachThreadInput"}
    found, seen = set(), set()

    def code_names(code):
        if id(code) in seen:
            return
        seen.add(id(code))
        found.update(banned & (set(code.co_names) | {c for c in code.co_consts if isinstance(c, str)}))
        for c in code.co_consts:
            if isinstance(c, types.CodeType):
                code_names(c)

    def visit(obj, depth=0):
        obj = inspect.unwrap(obj) if callable(obj) and hasattr(obj, "__wrapped__") else obj
        if inspect.isfunction(obj) or inspect.ismethod(obj):
            code_names(obj.__code__)
        elif inspect.isclass(obj) and depth < 3:
            for value in vars(obj).values():
                value = getattr(value, "__func__", value)
                visit(value, depth + 1)
        elif isinstance(obj, property):
            for f in (obj.fget, obj.fset, obj.fdel):
                if f:
                    visit(f, depth)

    if not isinstance(module, types.ModuleType):  # a class or a function: its own code only
        visit(getattr(module, "__func__", module))
        return found
    for attr, value in vars(module).items():
        if attr in banned:
            found.add(attr)
        target = inspect.unwrap(value) if callable(value) and hasattr(value, "__wrapped__") else value
        if getattr(target, "__module__", module.__name__) == module.__name__:
            visit(target)
    return found


def product_strings(package="backpost"):
    """Every string the loaded product code holds: the string constants of each function, method, lambda and
    comprehension of every module of `package` (an f-string gives its literal pieces) and the strings in module and
    class attributes. The emit-site checks of the replica harness read these, not the text of the files."""
    import importlib
    import pkgutil
    pkg = importlib.import_module(package)
    names = [pkg.__name__] + [m.name for m in pkgutil.walk_packages(pkg.__path__, pkg.__name__ + ".")
                              if not m.name.endswith("__main__")]
    return module_strings(*(importlib.import_module(name) for name in names))


def module_strings(*modules, names=False):
    """The strings the loaded code of `modules` holds (see product_strings); `names`: also the global and
    attribute names its code uses (co_names, e.g. "startfile" for os.startfile(...))."""
    import inspect
    import types
    found, seen = set(), set()

    def code(c):
        if id(c) in seen:
            return
        seen.add(id(c))
        if names:
            found.update(c.co_names)
        for k in c.co_consts:
            if isinstance(k, str):
                found.add(k)
            elif isinstance(k, types.CodeType):
                code(k)
            elif isinstance(k, (tuple, frozenset)):
                value(k, 0)

    def value(v, depth):
        if id(v) in seen or depth > 4:
            return
        if isinstance(v, str):
            found.add(v)
            return
        seen.add(id(v))
        v = getattr(v, "__func__", v)
        v = inspect.unwrap(v) if callable(v) and hasattr(v, "__wrapped__") else v
        if inspect.isfunction(v):
            code(v.__code__)
        elif isinstance(v, property):
            for f in (v.fget, v.fset, v.fdel):
                if f:
                    value(f, depth)
        elif inspect.isclass(v):
            for item in vars(v).values():
                value(item, depth + 1)
        elif isinstance(v, (tuple, list, set, frozenset)):
            for item in v:
                value(item, depth + 1)
        elif isinstance(v, dict):
            for k, item in v.items():
                value(k, depth + 1)
                value(item, depth + 1)

    for mod in modules:
        name = mod.__name__
        for attr in vars(mod).values():
            if isinstance(attr, types.ModuleType):
                continue
            target = inspect.unwrap(attr) if callable(attr) and hasattr(attr, "__wrapped__") else attr
            if getattr(target, "__module__", name) in (name, None) or not callable(target):
                value(target, 0)
    return found
