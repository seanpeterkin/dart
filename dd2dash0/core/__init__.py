"""Vendor-neutral Dash0 side of the migration tool.

Sources (dd2dash0.sources.<vendor>) read another tool's assets and build Dash0
documents with the builders in `assets`; `writer` turns a source's ConvertResult
into YAML files, Terraform, a report and (optionally) a validation run. Nothing
in this package knows about a particular vendor.
"""
