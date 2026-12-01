"""Check the server against the target Moodle version's requirements before updating.

The requirements come from the target branch's admin/environment.xml, the file
Moodle's own environment check uses, so nothing here is tied to one Moodle version.
Only the hard requirements that would make upgrade.php refuse to run after the new
code is already in place are checked: the minimum Moodle version to upgrade from,
the PHP version and the database server version."""
import logging
import os
import re
import subprocess
import xml.etree.ElementTree as ET

from modules.db_tools import db_host_args, resolve_db_tool, sanitize_db_output

QUERY_TIMEOUT = 30


def parse_version(text):
    """Leading dotted number of text as a tuple ("10.11.6-MariaDB" -> (10, 11, 6)), or None."""
    match = re.match(r"\s*(\d+(?:\.\d+)*)", text or "")
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def version_at_least(actual, minimum):
    """True if version tuple actual >= minimum, padding the shorter one with zeros."""
    length = max(len(actual), len(minimum))
    return actual + (0,) * (length - len(actual)) >= minimum + (0,) * (length - len(minimum))


def branch_version(release):
    """Moodle major.minor from a $release string ("5.2+ (Build: 20260420)" -> "5.2"), or None."""
    match = re.match(r"\s*(\d+\.\d+)", release or "")
    return match.group(1) if match else None


def parse_environment(xml_text, moodle_version):
    """Requirements for moodle_version ("5.2") from environment.xml:
    {"requires": "4.4", "php": "8.3.0", "databases": {"mariadb": "10.11.0", ...}},
    or None if the file has no entry for that version or cannot be parsed."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        logging.warning(f"Could not parse environment.xml: {e}")
        return None
    for moodle in root.iter("MOODLE"):
        if moodle.get("version") != moodle_version:
            continue
        php = moodle.find("PHP")
        database = moodle.find("DATABASE")
        return {
            "requires": moodle.get("requires"),
            "php": php.get("version") if php is not None and php.get("level") == "required" else None,
            "databases": {vendor.get("name"): vendor.get("version") for vendor in database.iter("VENDOR")}
            if database is not None and database.get("level") == "required" else {},
        }
    return None


def get_php_version():
    """PHP_VERSION of the php CLI that runs Moodle's scripts, or None."""
    try:
        result = subprocess.run(["php", "-r", "echo PHP_VERSION;"], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=QUERY_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        logging.warning(f"Could not determine the PHP version: {e}")
        return None
    if result.returncode != 0:
        logging.warning(f"Could not determine the PHP version: {result.stderr.strip()}")
        return None
    return result.stdout.strip()


def get_db_server_version(dbuser, dbpass, dbhost=None):
    """VERSION() of the database server ("10.11.6-MariaDB-0+deb12u1"), or None."""
    command = [resolve_db_tool("mariadb", "mysql"), "-u", dbuser, *db_host_args(dbhost), "-N", "-e", "SELECT VERSION();"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                env={**os.environ, "MYSQL_PWD": dbpass}, timeout=QUERY_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        logging.warning(f"Could not determine the database server version: {e}")
        return None
    if result.returncode != 0:
        logging.warning(f"Could not determine the database server version: {sanitize_db_output(result.stderr, dbpass)}")
        return None
    return result.stdout.strip()


def check_requirements(requirements, target, local_release=None, php_version=None, db_version=None):
    """Compare what is known about the server with the requirements of target
    ("5.2"). Unknown values are skipped with a warning. Returns the list of unmet
    requirements (empty: everything checked is fine)."""
    problems = []

    def compare(label, actual_text, minimum_text):
        actual, minimum = parse_version(actual_text), parse_version(minimum_text)
        if not minimum:
            return
        if not actual:
            logging.warning(f"{label} unknown; not checked against Moodle {target} (needs {minimum_text}).")
        elif version_at_least(actual, minimum):
            logging.info(f"{label} {actual_text} meets Moodle {target}'s requirement ({minimum_text} or newer).")
        else:
            problems.append(f"Moodle {target} needs {label} {minimum_text} or newer, found {actual_text}.")

    compare("an installed Moodle version of", local_release, requirements.get("requires"))
    compare("PHP", php_version, requirements.get("php"))
    if db_version:
        vendor = "mariadb" if "mariadb" in db_version.lower() else "mysql"
        name = "MariaDB" if vendor == "mariadb" else "MySQL"
        compare(name, db_version, requirements.get("databases", {}).get(vendor))
    for problem in problems:
        logging.error(problem)
    return problems
