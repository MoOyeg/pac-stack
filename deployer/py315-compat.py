"""Let ansible-core 2.21 run modules on Python 3.15 targets (e.g. Fedora 45).

ansible-core patches dataclasses._is_type, which Python 3.15 removed; its module payloads
then fail before running. This makes that one patch a no-op when the function is absent.
Remove once an ansible-core release supports Python 3.15.
"""
import pathlib
import sysconfig

base = pathlib.Path(sysconfig.get_paths()["purelib"]) / "ansible/module_utils/_internal/_patches"
init, dc = base / "__init__.py", base / "_dataclass_annotation_patch.py"
t = init.read_text()
old = "        return getattr(cls.target_container, cls.target_attribute)\n"
assert old in t, "ansible-core changed: review deployer/py315-compat.py"
init.write_text(t.replace(old, "        return getattr(cls.target_container, cls.target_attribute, None)\n"))
t = dc.read_text()
old = "    def is_patch_needed(cls) -> bool:\n"
assert old in t, "ansible-core changed: review deployer/py315-compat.py"
dc.write_text(t.replace(old, old + "        if not hasattr(dataclasses, '_is_type'):  # Python 3.15+\n            return False\n", 1))
print("patched", base)
