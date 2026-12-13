# Updating the Nox Remediate pin

1. Pick a reviewed commit from `klarlabs-studio/.github`'s `main` branch that contains the reusable `.github/workflows/nox-remediate.yml`. Copy its full 40-character commit SHA.
2. In your repository's `.github/workflows/nox-remediate.yml`, replace the SHA after `@` on the `uses:` line and keep the source ref in the comment, such as `# main`. Review the pinned workflow's inputs, token permissions, and `on.workflow_call.secrets` before updating the caller.
3. Run `actionlint .github/workflows/nox-remediate.yml` and open a PR with the pin update. A Nox version bump in the shared workflow takes effect in your repository when you update this pin.

The template passes only the optional `NOX_TOKEN`. Use a caller-scoped token with Contents, Pull requests, and Workflows write access for workflow-file updates and unattended PR checks. For dependency-only remediation, you can omit the `secrets` block and use the built-in `GITHUB_TOKEN`. PR checks triggered by that token can require approval.
