import ast
from pathlib import Path
from typing import Iterable


def _matches_module_prefix(module_name: str, target_prefix: str) -> bool:
    """Return True if module_name equals target_prefix or is a submodule of it."""
    return module_name == target_prefix or module_name.startswith(f"{target_prefix}.")


def _iter_imported_modules(
    source_code: str,
    package_parts: tuple[str, ...] = (),
) -> Iterable[tuple[str, str]]:
    """Yield (kind, resolved_module) pairs for Import and ImportFrom AST nodes."""
    tree = ast.parse(source_code)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield ("import", alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0 and package_parts:
                climb = node.level - 1
                base_parts = (
                    package_parts[: len(package_parts) - climb]
                    if climb <= len(package_parts)
                    else ()
                )
                prefix = ".".join(base_parts)
                mod = f"{prefix}.{mod}" if (prefix and mod) else (prefix or mod)
            if mod:
                yield ("from", mod)
            if mod == "services":
                for alias in node.names:
                    yield ("from", f"services.{alias.name}")


def find_illegal_imports(
    source_code: str,
    banned_modules: list[str],
    package_parts: tuple[str, ...] = (),
) -> list[str]:
    """Inspects AST to verify Google-style package visibility and ban illegal imports."""
    violations = []
    for kind, mod in _iter_imported_modules(source_code, package_parts=package_parts):
        for banned in banned_modules:
            if _matches_module_prefix(mod, banned):
                prefix = "Illegal import" if kind == "import" else "Illegal import from"
                violations.append(f"{prefix}: {mod}")
    return violations


def find_cross_service_imports(
    source_code: str,
    owner_service: str,
    package_parts: tuple[str, ...] = (),
) -> list[str]:
    """Enforce Single-Writer visibility: services/<owner_service> cannot import services.<other>."""
    imported = list(_iter_imported_modules(source_code, package_parts=package_parts))
    banned_targets = sorted(
        {
            f"services.{mod.split('.')[1]}"
            for _, mod in imported
            if mod.startswith("services.")
            and len(mod.split(".")) > 1
            and mod.split(".")[1] != owner_service
        }
    )
    if not banned_targets:
        return []
    return find_illegal_imports(source_code, banned_targets, package_parts=package_parts)


def scan_services_visibility(workspace_root: str | Path) -> list[str]:
    """Scan all .py files under services/ and enforce Single-Writer visibility boundaries."""
    root = Path(workspace_root)
    services_dir = root / "services"
    if not services_dir.is_dir():
        return []

    errors: list[str] = []
    for py_file in sorted(services_dir.rglob("*.py")):
        rel_path = py_file.relative_to(root)
        if len(rel_path.parts) < 3:
            continue
        owner_service = rel_path.parts[1]
        if owner_service.startswith("__"):
            continue
        package_parts = rel_path.parts[:-1]
        source = py_file.read_text(encoding="utf-8")
        try:
            violations = find_cross_service_imports(
                source,
                owner_service=owner_service,
                package_parts=package_parts,
            )
        except SyntaxError as exc:
            errors.append(f"VISIBILITY_SYNTAX_FAIL: {rel_path}:{exc.lineno}: {exc.msg}")
            continue
        for violation in violations:
            errors.append(
                f"VISIBILITY_BOUNDARY_VIOLATION: {rel_path} (//services/{owner_service}:__pkg__): {violation}"
            )
    return errors


def audit_package_boundaries_and_imports(workspace_root: str | Path) -> list[str]:
    """Audits cross-service visibility plus broken internal imports and missing BUILD/OWNERS."""
    root = Path(workspace_root)
    errors = scan_services_visibility(root)
    internal_roots = {"base", "net", "util", "production", "tools", "services"}
    core_pkgs = ("base", "net", "util", "production", "scripts", "tools", "bin", "g3doc", ".agents")

    for pkg in core_pkgs:
        pkg_dir = root / pkg
        if not pkg_dir.is_dir():
            continue
        if not (pkg_dir / "OWNERS").is_file():
            errors.append(f"OWNERS_MISSING: {pkg}/OWNERS")
        build_file = pkg_dir / "BUILD.bazel"
        if not build_file.is_file():
            errors.append(f"BUILD_MISSING: {pkg}/BUILD.bazel")
        else:
            btxt = build_file.read_text(encoding="utf-8", errors="ignore")
            for py_f in sorted(pkg_dir.glob("*.py")):
                if py_f.name != "__init__.py" and py_f.name not in btxt:
                    errors.append(f"ORPHAN_PY_FILE: {pkg}/{py_f.name} not declared in {pkg}/BUILD.bazel")

        for py_file in sorted(pkg_dir.glob("*.py")):
            try:
                source = py_file.read_text(encoding="utf-8")
                for _, mod in _iter_imported_modules(source, package_parts=(pkg,)):
                    top = mod.split(".")[0]
                    if top not in internal_roots:
                        continue
                    parts = mod.split(".")
                    if not (root / Path(*parts)).is_dir() and not (root / Path(*parts).with_suffix(".py")).is_file():
                        errors.append(f"BROKEN_IMPORT: {pkg}/{py_file.name} imports missing '{mod}'")
            except SyntaxError as exc:
                errors.append(f"SYNTAX_FAIL: {pkg}/{py_file.name}:{exc.lineno}: {exc.msg}")
    return errors
