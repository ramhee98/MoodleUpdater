import os
import pwd as passwd
import sys
import subprocess
import logging
from modules import child_processes  # noqa: F401 (keep_terminal for subprocess)
from modules.config_manager import SEPARATOR, ConfigManager


def git_environment(non_interactive):
    """Environment for git subprocesses. In non-interactive mode git and ssh must
    never wait for a username, password or passphrase: terminal prompts are
    disabled and ssh runs in batch mode. Credentials that are already set up
    (credential helpers, ssh keys/agents, tokens in the URL) keep working."""
    env = dict(os.environ)
    if non_interactive:
        env['GIT_TERMINAL_PROMPT'] = '0'
        env['GCM_INTERACTIVE'] = 'never'
        env['SSH_ASKPASS_REQUIRE'] = 'never'
        # Respect an explicitly configured ssh command; otherwise force batch mode.
        env.setdefault('GIT_SSH_COMMAND', 'ssh -o BatchMode=yes')
    return env


def git_stdin(non_interactive):
    """stdin for git subprocesses: closed in non-interactive mode, so nothing can block reading it."""
    return subprocess.DEVNULL if non_interactive else None


def checkout_owner(path):
    """The passwd entry of the user owning the checkout at path when root runs it and
    that user is not root, else None. Raises KeyError if the owner has no account.

    Self-update then runs git as that user: files git writes stay theirs (as root
    they became root's, and the owner could no longer edit or pull), and their git
    hooks and config never run with root's rights."""
    if os.geteuid() != 0:
        return None
    try:
        uid = os.stat(os.path.join(path, '.git')).st_uid
    except OSError:
        return None
    return None if uid == 0 else passwd.getpwuid(uid)


def _as_user(owner, env=None):
    """subprocess.run arguments that run the command as owner (a passwd entry), or {}."""
    if owner is None:
        return {}
    env = dict(env if env is not None else os.environ)
    env.update(HOME=owner.pw_dir, USER=owner.pw_name, LOGNAME=owner.pw_name)
    return {"user": owner.pw_uid, "group": owner.pw_gid,
            "extra_groups": os.getgrouplist(owner.pw_name, owner.pw_gid), "env": env}


class GitManager:
    """Handles Git operations such as fetching commit details and self-updating the script."""

    @staticmethod
    def get_commit_details(commit_hash, pwd, owner=None):
        """Retrieve commit details (time, author, summary) for a given commit hash."""
        try:
            result = subprocess.run(
                ['git', '-C', pwd, 'show', '-s', '--format=%ci|%an|%s', commit_hash],
                capture_output=True, text=True, check=True, **_as_user(owner)
            )
            # Use maxsplit=2 so a commit summary containing literal '|' is
            # preserved intact rather than truncated or causing the length
            # check below to fail.
            output = result.stdout.strip().split('|', 2)

            if len(output) == 3:
                return output  # Returns (time, author, summary)
            else:
                logging.warning(f"Unexpected output format from Git for commit {commit_hash}: {output}")
                return "Unknown", "Unknown", "Unknown"

        except subprocess.CalledProcessError as e:
            logging.error(f"Failed to retrieve commit details for {commit_hash}: {e.stderr}")
        except FileNotFoundError:
            logging.error("Git command not found. Ensure Git is installed and accessible.")
        except Exception as e:
            logging.error(f"Unexpected error retrieving commit details: {e}")

        return "Unknown", "Unknown", "Unknown"

    @staticmethod
    def _git(pwd, *args, non_interactive=False, owner=None):
        """Run a git command in pwd (as owner, a passwd entry, if given). Returns its
        stripped stdout, or None (after logging the error) if it failed."""
        env = git_environment(non_interactive)
        try:
            result = subprocess.run(['git', '-C', pwd, *args], capture_output=True, text=True, check=True,
                                    stdin=git_stdin(non_interactive), cwd=pwd, keep_terminal=not non_interactive,
                                    **({"env": env} | _as_user(owner, env)))
        except subprocess.CalledProcessError as e:
            logging.error(f"git {' '.join(args)} failed: {e.stderr.strip()}")
            return None
        except FileNotFoundError:
            logging.error("Git command not found. Ensure Git is installed and accessible.")
            return None
        return result.stdout.strip()

    @staticmethod
    def self_update(pwd, CONFIG_PATH, CONFIG_TEMPLATE_PATH, non_interactive=False):
        """Check if running inside a Git repo, ensure no local changes, and pull the latest changes."""
        logging.info(SEPARATOR)
        logging.info("Starting self-update process...")
        try:
            git_dir = os.path.join(pwd, '.git')
            if not os.path.exists(git_dir):
                logging.warning("Not a Git repository. Skipping self-update.")
                return
            try:
                owner = checkout_owner(pwd)
            except KeyError:
                logging.warning(f"{pwd} is owned by a user id without an account. Skipping self-update.")
                return
            if owner:
                logging.info(f"Running git as {owner.pw_name}, the owner of {pwd}, so pulled files stay theirs.")

            current_branch = GitManager._git(pwd, 'rev-parse', '--abbrev-ref', 'HEAD', owner=owner)
            current_commit = GitManager._git(pwd, 'rev-parse', 'HEAD', owner=owner)
            if current_branch is None or current_commit is None:
                logging.info("Continuing with the current version.")
                return
            logging.info(f"Current branch: {current_branch}")

            current_commit_time, current_commit_author, current_commit_summary = GitManager.get_commit_details(current_commit, pwd, owner)
            logging.info(f"Current commit: {current_commit}")
            logging.info(f"Commit time: {current_commit_time}")
            logging.info(f"Author: {current_commit_author}")
            logging.info(f"Summary: {current_commit_summary}")

            # Check for uncommitted changes
            status = GitManager._git(pwd, 'status', '--porcelain', owner=owner)
            if status is None:
                logging.info("Continuing with the current version.")
                return
            if status:
                logging.warning("Local changes detected. Skipping self-update to avoid conflicts.")
                ConfigManager.check_config_differences(CONFIG_PATH, CONFIG_TEMPLATE_PATH)
                return

            # Pull the latest changes from the remote repository to update the script.
            logging.info("Checking for updates...")
            if GitManager._git(pwd, 'pull', '--rebase', non_interactive=non_interactive, owner=owner) is None:
                logging.info("Continuing with the current version.")
                ConfigManager.check_config_differences(CONFIG_PATH, CONFIG_TEMPLATE_PATH)
                return

            # Compare commits rather than parsing git's (localized) output: matching
            # "Already up to date." failed under other locales and caused a restart loop.
            updated_commit = GitManager._git(pwd, 'rev-parse', 'HEAD', owner=owner)
            if updated_commit is None or updated_commit == current_commit:
                logging.info("The script is already up to date.")
                ConfigManager.check_config_differences(CONFIG_PATH, CONFIG_TEMPLATE_PATH)
                return

            updated_commit_time, updated_commit_author, updated_commit_summary = GitManager.get_commit_details(updated_commit, pwd, owner)

            logging.info(f"Updated from commit {current_commit} to commit {updated_commit} on branch {current_branch}")
            logging.info("Old commit details:")
            logging.info(f"  Time: {current_commit_time}")
            logging.info(f"  Author: {current_commit_author}")
            logging.info(f"  Summary: {current_commit_summary}")
            logging.info("New commit details:")
            logging.info(f"  Time: {updated_commit_time}")
            logging.info(f"  Author: {updated_commit_author}")
            logging.info(f"  Summary: {updated_commit_summary}")

            ConfigManager.check_config_differences(CONFIG_PATH, CONFIG_TEMPLATE_PATH)

            # Restart the script with the updated version
            logging.info("Restarting the script...")
            logging.info(SEPARATOR)
            os.execv(sys.executable, [sys.executable] + sys.argv)

        except Exception as e:
            logging.error(f"Error during self-update: {e}")
            logging.info("Continuing with the current version.")
