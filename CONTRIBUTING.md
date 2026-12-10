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

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
