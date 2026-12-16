# Changelog

<!--next-version-placeholder-->
## [Unreleased]

## [2.2.0] - 2026-12-16

### Fixed
- Sync now exits with a non-zero status and a summary when any clone/pull fails; failures in worker threads were previously discarded and the run reported success
- Tree discovery no longer loses projects or subgroups under `--api-concurrency` > 1 (concurrent, unsynchronized tree mutation)
- Tree discovery uses a single bounded pool of `--api-concurrency` workers instead of nested per-level thread pools, so deep hierarchies no longer spawn thousands of threads
- Projects shared with a group are no longer listed (and cloned) twice when shared projects are included
- Two projects that map to the same local folder are no longer synced into it concurrently: the second is skipped with a warning
- `--group-search` matching a subgroup, and groups reachable only through a subgroup membership, are no longer dropped; such groups are placed under their full path
- Include/exclude patterns now match groups as documented: excluding a group removes its subtree, including a group keeps its subtree
- `GITLABBER_API_RATE_LIMIT` is now honored (it was read but never applied)
- `-f/--file` no longer needs a reachable GitLab, a URL or a token
- Out-of-range `--api-concurrency` values and invalid `GITLABBER_*` environment values are reported as errors instead of tracebacks
- Errors (authentication, `--fail-fast`, sync failures) are printed with their suggestion and exit with status 1 instead of a Python traceback

### Security
- The GitLab token is masked in all log output (including git command lines and tracebacks) and in error messages
- Trees printed with `-p --print-format yaml/json` no longer contain the token; when such a file is loaded with `-f`, the token is added back to HTTP(S) URLs unless `--hide-token` is set
- Tracebacks no longer print local variables, which could include the token

### Added
- `--api-rate-limit N` option (requests per hour). Client-side rate limiting is now off by default (it was 2000/hour, which stalled discovery on medium-size instances) and, when set, counts every HTTP request including pagination

### Changed
- Upgraded pinned dependencies to latest: GitPython 3.2.1, python-gitlab 9.0.1, PyYAML 6.0.5, typer 0.29.3, pydantic 2.14.4, pydantic-settings 2.16.4, urllib3 2.8.1
- Recompiled documentation build dependencies (Sphinx 9.1.1, soupsieve 4.1.5 and others)

## [2.1.2] - 2026-09-26

### Security
- **Upgraded GitPython to 3.1.62** to address multiple advisories (command injection via git option bypasses, RCE via git-config injection, arbitrary file read/write/overwrite, path traversal)
- **Upgraded urllib3 to 2.8.0** to address decompression-bomb and cross-origin header forwarding advisories
- Upgraded documentation build dependencies (soupsieve, idna, Pygments, requests, Jinja2)

### Changed
- `urllib3` is no longer pinned to `2.5.0`; now requires `urllib3>=2.7.0`
- Minimum `GitPython` version raised to `3.1.59`
- Upgraded python-gitlab to 8.5.0, rich to 15.0.0, typer to 0.27.2, pydantic to 2.13.5, pydantic-settings to 2.15.0
- Pinned ruff lint rule selection to the classic defaults so new ruff releases don't break CI
- Suppress urllib3 connection pool warnings unless verbose mode is enabled

## [2.1.1] - 2025-12-17

### Fixed
- **Fixed `--use-fetch` creating bare repositories**: The `--use-fetch` flag now correctly creates normal repositories with a working tree, instead of bare mirror repositories. This fixes the regression introduced in PR #100 where `--use-fetch` was incorrectly using `--mirror` during clone operations.
- **Added `--mirror` flag for backup use cases**: Introduced a new `--mirror` flag specifically for creating bare mirror repositories (for backup purposes). The `--mirror` flag automatically uses `fetch` instead of `pull` for updates, preserving the original backup functionality while fixing the `--use-fetch` behavior.

### Changed
- **Separated concerns between `--use-fetch` and `--mirror`**: 
  - `--use-fetch`: Creates normal repositories with working tree, uses `fetch` instead of `pull` for updates
  - `--mirror`: Creates bare mirror repositories for backups, automatically uses `fetch` for updates
- Updated documentation to clarify the difference between the two flags

### Added
- Comprehensive test coverage for all flag combinations to ensure `--use-fetch` and `--mirror` work correctly together without conflicts

Fixes [#158](https://github.com/ezbz/gitlabber/issues/158)

## [2.1.0] - 2025-11-19

### Added
- **Secure Token Storage**: Store GitLab tokens securely using OS-native keyring
  - macOS: Keychain
  - Linux: Secret Service API (GNOME Keyring, KWallet)
  - Windows: Windows Credential Manager
- **Automatic Token Retrieval**: Tokens are automatically retrieved from secure storage if no CLI token is provided
- **Token Resolution Priority**: CLI → Stored → Environment Variable
- **`--store-token` CLI Flag**: Store tokens securely in OS keyring (requires `keyring` package)
- **Docker Testing Infrastructure**: Test on Ubuntu environment matching CI
  - `Dockerfile.test` for Ubuntu/Python 3.11 testing environment
  - `docker-compose.test.yml` for easy test execution
  - `scripts/test-docker.sh` helper script
- **Comprehensive Token Storage Documentation**: Added usage examples and best practices to README files
- **Docker Testing Documentation**: Added guide to `DEVELOPMENT.md` for running tests in Docker

### Changed
- Token resolution now includes secure storage as a source (automatic fallback)
- Updated GitHub Actions workflow:
  - Use `actions/setup-python@v5` (from v2)
  - Use `actions/checkout@v4` (from v3)
  - Added pip caching with `actions/cache@v4` for faster builds
  - Added `ruff` linting step
  - Added `mypy` type checking step
  - Install test dependencies with `[test]` extra

### Fixed
- Fixed all previously skipped CLI tests (`test_version_option`, `test_missing_token_error`, `test_missing_url_error`, `test_missing_dest_error`, `test_print_tree`, `test_sync_tree`)
- Fixed all previously skipped integration tests (`test_help`, `test_version`)
- Fixed environment isolation issues that caused CI test failures
- Fixed token resolution to properly check secure storage before falling back to environment variables
- Fixed all ruff linting errors (unused imports, f-strings without placeholders, equality comparisons)

### Security
- Tokens stored encrypted at rest by OS keyring
- Graceful fallback to environment variables if keyring unavailable
- No breaking changes to existing security practices

## [2.0.0] - 2025-11-18

### Added
- **Major Performance Feature**: Add `--api-concurrency` option for parallel API calls during tree building. This dramatically speeds up tree discovery for large GitLab instances with many groups and subgroups. Real-world performance improvements: **4-6x speedup** (e.g., 96s → 16-21s for instances with 21+ subgroups). The feature includes:
  - Parallel group processing at the top level
  - Parallel subgroup detail fetching (batch processing)
  - Parallel subgroups and projects fetching within each group
  - Automatic connection pool sizing to prevent urllib3 warnings
  - Thread-safe rate limiting to respect GitLab API limits
  - Configurable via `--api-concurrency N` (default: 5, range: 1-20) or `GITLABBER_API_CONCURRENCY` environment variable
  - Optional `--api-rate-limit` to set custom rate limits (default: 2000 requests/hour)
- **Enhanced Progress Reporting**: Progress bars now show estimated time remaining (ETA) and current operation details (cloning, pulling, fetching, processing)
- **Actionable Error Messages**: Error messages now include context-specific suggestions with actionable steps and links to documentation
- **Pydantic-based Configuration**: Configuration management with automatic validation and environment variable support
- **Environment Variable Support**: All configuration options can now be set via environment variables (e.g., `GITLABBER_API_CONCURRENCY`, `GITLABBER_TOKEN`)
- **Comprehensive Documentation**: Added module-level docstrings, API documentation, `DEVELOPMENT.md` with architecture docs, and enhanced `CONTRIBUTING.md`
- **Pre-commit Hooks**: Added pre-commit hooks with black, ruff, mypy, and isort for code quality
- **Test Utilities**: Added comprehensive test helpers and utilities for better test organization
- **Performance Tests**: Added performance benchmarks and e2e tests for API concurrency
- **Custom Exception Hierarchy**: Structured exception classes for better error handling

### Changed
- **BREAKING**: Require Python 3.11 or newer (dropped Python 3.9 and 3.10 support)
- **BREAKING**: Migrate CLI implementation from argparse to Typer for modern option parsing and help output
- **BREAKING**: Replace tqdm-based progress bars with Rich for improved CLI UX (different visual appearance)
- Convert CLI enums to `enum.StrEnum` for clearer string semantics
- Modernize type hints throughout codebase (`list[str]` instead of `List[str]`)
- Convert `GitAction` to `@dataclass` for better code clarity
- Use `pathlib.Path` consistently throughout codebase
- Refactor `GitlabTree` into smaller, focused components:
  - `GitlabTreeBuilder`: Builds tree structure
  - `TreeFilter`: Handles filtering logic (functional approach)
  - `UrlBuilder`: Centralized URL construction
- Extract git operations into separate classes:
  - `GitRepository`: Wraps git operations for a single repo
  - `GitActionCollector`: Collects git actions
  - `GitSyncManager`: Manages concurrent git operations
- Improve tree filtering with functional approach and predicate composition
- Enhance error handling with specific exceptions and better context
- Improve input validation with `urllib.parse` for URLs
- Update dependencies: anytree 2.13.0, GitPython 3.1.45, python-gitlab 7.0.0, PyYAML 6.0.3
- Automatically configure HTTP connection pool size based on `--api-concurrency` to prevent connection pool warnings
- Improve test coverage from 92% to 97%
- Standardize logging (use `log.critical()` instead of `log.fatal()`)
- Use f-strings consistently throughout codebase

### Removed
- Remove unused `typing` dependency (built-in since Python 3.5+)
- Remove unused `docopt` dependency
- Remove refactoring-related comments from codebase
- Remove unused enum argparse methods (handled by Typer)

### Fixed
- Fix error handling to provide actionable suggestions
- Fix progress reporting to show accurate ETA
- Fix connection pool warnings with dynamic sizing
- Fix test coverage gaps in error handling and edge cases


## [1.2.8] - 25/3/2025
### Added
- Add support for shared projects fetching
### Changed
### Deprecated
### Removed
### Fixed
### Security


## [1.2.7] - 26/1/2024
### Added
- Add support for Python 3.13
### Changed
- Update dependencies
### Deprecated
### Removed
- Support for Python 3.8 (python gitlab library dropped support for it)
### Fixed
### Security


## [1.2.6] - 02/07/2024
### Added
- Added ability to provide git options to the GitPython clone/update method to support things like shallow clone (e.g., --depth=1)
### Changed
### Deprecated
### Removed
### Fixed
### Security

## [1.2.5] - 02/07/2024
### Added
- Added ability to clone a user's personal projects
### Changed
### Deprecated
### Removed
### Fixed
### Security


## [1.2.4] - 02/07/2024
### Added
### Changed
- Fix archived parameter incorrectly passed to api - there's no support for archived subgroups in the groups.subgroups API
- Introduce new paramter group-search, only groups matching the search term will be fetched from the API - using an SQL full Like on the name or the path of the group (useful for large projects), see: https://docs.gitlab.com/ee/api/groups.html#search-for-group
- Fix showing elapsed time as None when progress bar is disabled (verbose mode)
- Fix args not printing in verbose mode
- Fix cloning of subgroups throws a git error, new type attributes on nodes ensures only projects are clone
### Deprecated
### Removed
### Fixed
### Security



## [1.2.3] - 01/07/2024
### Added
### Changed
- fix pypi documentation
### Deprecated
### Removed
### Fixed
### Security

## [1.2.2] - 01/07/2024
### Added
### Changed
- debug statements for inclusion
- get all for groups
### Deprecated
### Removed
### Fixed
### Security
- 
## [1.2.1] - 30/06/2024
### Added
### Changed
### Deprecated
### Removed
### Fixed
### Security
- move to latest urllib3 release for security improvments

## [1.2.0] - 30/06/2024

### Added
- Support new GitPython API (iterator depracation, pagination support)
- Support for excluding shared projects
- Support for fetching repositories instead of cloning (--mirror)
- Support for omitting the token from the URL in HTTP mode
### Changed
- Update depedencies for GiyPython, Python-Gitlab and others
### Deprecated
### Removed
### Fixed
### Security


## [1.1.9] - 12/07/2021

### Added
### Changed
- Update depedencies
### Deprecated
### Removed
### Fixed
### Security
## [1.1.8]  - 24/03/2021

### Added
### Changed
 - Changelog standartization
### Deprecated
### Removed
### Fixed
 - Fix recursive flag
### Security


## [1.1.7]  - 15/03/2021

### Added
### Changed
 - Move to GH actions
### Deprecated
### Removed
### Fixed
### Security
## [1.1.6] - 11/03/2021

### Added
### Changed
- Update depedencies
### Deprecated
### Removed
### Fixed
### Security
## [1.1.4] - 10/03/2021
### Added
### Changed
### Deprecated
### Removed
### Fixed
- Fixes to naming strategy
### Security
## [1.1.3] - 08/03/2021
### Added
- Support git submodules

### Changed
### Deprecated
### Removed
### Fixed
### Security
## [1.1.2] - 22/02/2021
### Added
- Support different local folder naming strategy (project path/name)
- support CA bundles 

### Changed
### Deprecated
### Removed
### Fixed
### Security
## [1.1.1] - 01/05/2021
### Added
 - Added concurrency 

### Changed
### Deprecated
### Removed
### Fixed
- Fix for pattern matching filtering out parents with relevant children
- Fix Gitlab groups API change not returning subgroups
### Security
## [1.1.0] - - 11/05/2020
### Added
- Add support for HTTP clone via CLI argument or ENV variable
### Changed
### Deprecated
### Removed
### Fixed
### Security
 ## [1.0.9] - 10/04/2020
### Added

- Documentation Changes
### Changed
### Deprecated
### Removed
### Fixed
### Security
 ## [1.0.8] - 28/03/2020
### Added

- First published version on PyPi
### Changed
### Deprecated
### Removed
### Fixed
### Security

[unreleased]: https://github.com/ezbz/gitlabber/compare/v2.1.0...HEAD
[2.1.0]: https://github.com/ezbz/gitlabber/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/ezbz/gitlabber/compare/v1.2.8...v2.0.0
[1.2.8]: https://github.com/ezbz/gitlabber/compare/v1.2.7...v1.2.8
[1.2.7]: https://github.com/ezbz/gitlabber/compare/v1.2.6...v1.2.7
[1.2.6]: https://github.com/ezbz/gitlabber/compare/v1.2.5...v1.2.6
[1.2.5]: https://github.com/ezbz/gitlabber/compare/v1.2.4...v1.2.5
[1.2.4]: https://github.com/ezbz/gitlabber/compare/v1.2.3...v1.2.4
[1.2.3]: https://github.com/ezbz/gitlabber/compare/v1.2.2...v1.2.3
[1.2.2]: https://github.com/ezbz/gitlabber/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/ezbz/gitlabber/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/ezbz/gitlabber/compare/v1.1.9...v1.2.0
[1.1.9]: https://github.com/ezbz/gitlabber/compare/v1.1.8...v1.1.9
[1.1.8]: https://github.com/ezbz/gitlabber/compare/v1.1.7...v1.1.8
[1.1.7]: https://github.com/ezbz/gitlabber/compare/v1.1.6...v1.1.7
[1.1.6]: https://github.com/ezbz/gitlabber/compare/v1.1.4...v1.1.6
[1.1.4]: https://github.com/ezbz/gitlabber/compare/v1.1.3...v1.1.4
[1.1.3]: https://github.com/ezbz/gitlabber/compare/v1.1.2...v1.1.3
[1.1.2]: https://github.com/ezbz/gitlabber/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/ezbz/gitlabber/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/ezbz/gitlabber/compare/v1.0.9...v1.1.0
[1.0.9]: https://github.com/ezbz/gitlabber/compare/v1.0.8...v1.0.9
[1.0.8]: https://github.com/ezbz/gitlabber/releases/tag/v1.0.8
