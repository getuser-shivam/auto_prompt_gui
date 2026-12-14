import unittest
from unittest.mock import patch

from git_sync import GitSyncError, sync_git_project


class GitSyncSafetyTests(unittest.TestCase):
    def test_dirty_worktree_blocks_push_before_remote_or_git_changes(self):
        project = {
            "project_path": "C:/Projects/iCampus_Website",
            "repo_root": "C:/Projects/iCampus_Website",
            "branch": "main",
            "remote_url": "https://github.com/example/iCampus_Website.git",
            "dirty": True,
            "status": " M src/App.tsx\n?? public/media/",
        }

        with patch("git_sync.inspect_git_project", return_value=project), patch("git_sync._run_git") as run_git:
            with self.assertRaisesRegex(GitSyncError, "Refusing Git push") as raised:
                sync_git_project(project["project_path"], "", "push")

        self.assertIn("No files were staged, overwritten, or pushed", str(raised.exception))
        run_git.assert_not_called()

    def test_dirty_worktree_blocks_pull_before_remote_or_git_changes(self):
        project = {
            "project_path": "C:/Projects/iCampus_Website",
            "repo_root": "C:/Projects/iCampus_Website",
            "branch": "main",
            "remote_url": "https://github.com/example/iCampus_Website.git",
            "dirty": True,
            "status": " M src/App.tsx",
        }

        with patch("git_sync.inspect_git_project", return_value=project), patch("git_sync._run_git") as run_git:
            with self.assertRaisesRegex(GitSyncError, "Refusing Git pull"):
                sync_git_project(project["project_path"], "", "pull")

        run_git.assert_not_called()


if __name__ == "__main__":
    unittest.main()
