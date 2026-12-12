# Contributing to Vinci Narrator

Thank you for your interest in contributing to Vinci Narrator!

## How to Contribute

### Reporting Bugs

1. **Check existing issues** - Search for similar bugs before creating a new one
2. **Create a detailed bug report** including:
   - Clear title and description
   - Steps to reproduce
   - Expected vs actual behavior
   - Environment details (OS, Docker version, etc.)
   - Any relevant logs

### Suggesting Features

1. **Open a discussion** - Before creating a feature request, open a GitHub Discussion
2. **Describe the use case** - Why do you need this feature?
3. **Propose a solution** - How should it work?

### Pull Requests

1. **Fork the repository**
2. **Create a feature branch**: `git checkout -b feature/my-feature`
3. **Follow the commit convention**: `type(scope): description`
   - `feat`: New feature
   - `fix`: Bug fix
   - `docs`: Documentation
   - `style`: Code style
   - `refactor`: Code refactoring
   - `test`: Tests
   - `chore`: Maintenance
4. **Write tests** for new functionality
5. **Ensure tests pass** before submitting
6. **Update documentation** if needed
7. **Submit your PR**

## Development Setup

### Prerequisites
- Docker & Docker Compose
- Python 3.12+ (for local testing)
- Git

### Local development

Follow the [standalone quick start](tts-service/QUICKSTART.md) for a compatible server. Use the [legacy setup guide](n8n/SETUP_GUIDE.md) for Ghost integration.

### Running tests

Run the installer and client tests from the repository root. They use fixtures and mocked HTTP. Install the Docker Compose plugin to include configuration parsing in the test run.

```bash
python -m pip install ./cli pytest
python -m pytest -q tests
```

The backend has a separate [service test suite](tts-service/README.md#running-tests).

## Code Style

- **Python**: Follow PEP 8, use type hints
- **Shell scripts**: Use `shellcheck` for linting
- **Commit messages**: Conventional Commits format

## Publishing a release

Pull requests and ordinary pushes to `main` run validation. For a public release, the authorized release operator first confirms approval and passing CI for the current `main` commit. Then run **Version and tag** in GitHub Actions with `main` selected, or dispatch it with the GitHub CLI.

```bash
gh workflow run versioning.yml --ref main
```

The versioning workflow uses the existing `RELEASE_TOKEN` secret to fetch full history and run Python Semantic Release. It updates the version and changelog and pushes the version tag when a release is warranted. The existing [tag workflow](.github/workflows/release.yml) runs on `v*` tag pushes and publishes the GitHub release with its generated title and notes. Check both runs and verify the resulting tag and release.

If checkout fails, have the release owner verify the publishing credential and its repository access. Tag pushes made with the workflow's built-in `GITHUB_TOKEN` do not start the tag workflow. Before retrying a failed release, check whether it already created a version commit, tag or GitHub release.

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
