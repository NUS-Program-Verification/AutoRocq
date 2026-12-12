"""Materialize the pinned Why3 sources with compatibility for the selected Mathlib."""

from pathlib import Path


def prepare():
    project = Path(__file__).resolve().parent
    source = project.parents[1] / "NTP4VC" / "generation" / "lean"
    output = project / ".lake" / "ntp4vc"
    if not (source / "Why3" / "Base.lean").is_file():
        raise RuntimeError("Initialize NTP4VC with: git submodule update --init NTP4VC")
    sources = [source / "Why3.lean", *sorted((source / "Why3").rglob("*.lean"))]
    for src in sources:
        relative = src.relative_to(source)
        dst = output / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        if relative.as_posix() == "Why3/Base.lean":
            text = src.read_text()
            old = "List.Sorted LE.le l"
            if text.count(old) != 1:
                raise RuntimeError("The pinned Why3/Base.lean no longer matches its compatibility rule")
            # Mathlib 4.21 defined List.Sorted as List.Pairwise.
            text = text.replace(old, "List.Pairwise LE.le l")
            if dst.is_symlink():
                dst.unlink()
            if not dst.exists() or dst.read_text() != text:
                dst.write_text(text)
        elif not dst.is_symlink() or dst.resolve() != src:
            dst.unlink(missing_ok=True)
            dst.symlink_to(src)


if __name__ == "__main__":
    prepare()
