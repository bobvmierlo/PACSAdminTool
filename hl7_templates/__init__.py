"""
HL7 Template Loader
===================
Reads all .hl7 files from the hl7_templates/ folder and returns them
as a list of dicts, sorted by filename so the order is predictable.

Each .hl7 file has a simple format:
  - Lines starting with '#' are metadata/comments.
    # name: <display name>
    # description: <help text>
  - All other lines are the message body (one segment per line).
    Segments are joined with \\r (carriage return) as required by MLLP.

This module is imported by:
  - gui/app.py  (desktop GUI)
  - web/server.py  (web backend — exposes templates via REST API)
"""
from __future__ import annotations

import glob
import os
import re
import sys


def _templates_dir() -> str:
    """Return the hl7_templates directory, handling PyInstaller one-file bundles."""
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, "hl7_templates")
    return os.path.dirname(os.path.abspath(__file__))


# The folder that contains all .hl7 template files.
TEMPLATES_DIR = _templates_dir()


def custom_dir() -> str:
    """Folder for messages saved by users.

    In the data directory, so they survive an update: the program's own
    folder is replaced then (and is temporary in the packaged .exe).
    """
    from config.manager import APP_DIR
    return os.path.join(APP_DIR, "hl7_templates")


def template_filename(name: str) -> str:
    """A safe file name for a message called *name*."""
    safe = re.sub(r"[^\w\- ]", "", name).strip().replace(" ", "_")
    return f"{safe or 'Custom_Template'}.hl7"


def save_template(name: str, body: str, description: str = "",
                  host: str = "", port: int | None = None) -> str:
    """Store a message for later use; returns its file name."""
    def line(text) -> str:
        return " ".join(str(text).split())
    lines = [f"# name: {line(name)}"]
    if description:
        lines.append(f"# description: {line(description)}")
    if host:
        lines.append(f"# host: {line(host)}")
    if port:
        lines.append(f"# port: {int(port)}")
    lines += body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    filename = template_filename(name)
    os.makedirs(custom_dir(), exist_ok=True)
    with open(os.path.join(custom_dir(), filename), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return filename


def delete_template(filename: str) -> bool:
    """Delete a saved message. The ones that come with the program stay."""
    if os.path.basename(filename) != filename or not filename.endswith(".hl7"):
        return False
    try:
        os.remove(os.path.join(custom_dir(), filename))
        return True
    except FileNotFoundError:
        return False


def load_templates() -> list[dict]:
    """
    Read the *.hl7 files that come with the program and those saved by
    users, and return them as a list of dicts sorted by file name:

      [
        {
          "name":        "ORM^O01 - Radiology Order",
          "description": "Sent by RIS/HIS to PACS ...",
          "body":        "MSH|^~\\&|...\\rPID|...\\r...",
          "filename":    "ORM_O01_RadiologyOrder.hl7",
          "host": "", "port": None,      # destination, when one was saved
          "custom": False,               # saved by a user, so deletable
        },
        ...
      ]

    Files are sorted alphabetically by filename so the order in the
    dropdown is consistent and predictable.
    """
    templates = []
    # A saved message replaces a standard one with the same file name.
    files = {}
    for folder, custom in ((TEMPLATES_DIR, False), (custom_dir(), True)):
        for filepath in glob.glob(os.path.join(glob.escape(folder), "*.hl7")):
            files[os.path.basename(filepath)] = (filepath, custom)

    for filename, (filepath, custom) in sorted(files.items()):
        try:
            template = _parse_template_file(filepath, filename)
            template["custom"] = custom
            templates.append(template)
        except Exception as e:
            # Don't crash if one file is malformed — just skip it and warn
            import logging
            logging.getLogger(__name__).warning(
                f"Could not load HL7 template '{filename}': {e}")

    return templates


def _parse_template_file(filepath: str, filename: str) -> dict:
    """
    Parse a single .hl7 file into a template dict.

    Metadata lines (starting with #) are stripped from the body.
    The remaining lines are joined with \\r to form the HL7 message.
    """
    name        = filename.replace(".hl7", "").replace("_", " ")
    description = ""
    body_lines  = []
    host, port  = "", None

    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n").rstrip("\r")

            if line.startswith("# name:"):
                # Extract the display name after "# name:"
                name = line[len("# name:"):].strip()

            elif line.startswith("# description:"):
                # Extract the description after "# description:"
                description = line[len("# description:"):].strip()

            elif line.startswith("# host:"):
                host = line[len("# host:"):].strip()

            elif line.startswith("# port:"):
                text = line[len("# port:"):].strip()
                port = int(text) if text.isdigit() else None

            elif line.startswith("#"):
                # Other comment lines — ignore
                pass

            else:
                # Non-comment line = part of the HL7 message body
                body_lines.append(line)

    # Join segments with \r (MLLP/HL7 segment separator)
    # Strip any trailing empty lines to keep the message clean
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()
    while body_lines and not body_lines[0].strip():
        body_lines.pop(0)
    body = "\r".join(body_lines)

    return {
        "name":        name,
        "description": description,
        "body":        body,
        "filename":    filename,
        "host":        host,
        "port":        port,
    }


def get_template_by_name(name: str) -> dict | None:
    """Find a template by its display name. Returns None if not found."""
    for tmpl in load_templates():
        if tmpl["name"] == name:
            return tmpl
    return None
