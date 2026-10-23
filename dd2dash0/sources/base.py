"""What a source (a tool we migrate from) implements.

A source reads its tool's assets and returns Dash0 documents built with dd2dash0.core.assets,
wrapped in a ConvertResult. Everything after that (file names, Terraform, report, validation)
is shared, so a new source only has to understand its own tool.

To add a source:
  1. Create dd2dash0/sources/<key>/__init__.py with a Source subclass and `SOURCE = YourSource()`.
  2. Register it in dd2dash0/sources/__init__.py.
  3. Add fixtures under tests/fixtures/<key>/ and a golden test, like tests/test_golden.py.
"""
from ..core.model import SourceInfo


class Source:
    info = SourceInfo(key="", display="")

    # ---- CLI wiring
    def add_export_args(self, parser):
        """Filters for `export` / `migrate` (credentials come from the environment)."""

    def add_convert_args(self, parser):
        """Extra options for `convert` / `migrate`."""

    # ---- work
    def export(self, args, out_dir):
        """Download assets from the tool into out_dir (the bundle)."""
        raise NotImplementedError

    def convert(self, args, bundle_dir):
        """Read a bundle and return a dd2dash0.core.model.ConvertResult."""
        raise NotImplementedError

    def compare(self, args, out_dir):
        """Optional: evaluate migrated alerts in the source tool and in Dash0, side by side."""
        raise NotImplementedError(f"compare is not available for {self.info.display}")
