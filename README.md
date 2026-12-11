# AI WhatsApp Assistant

**Integrated review fixes** · Technical review snapshot

A multi-tenant AI-assisted WhatsApp messaging and appointment management system, designed around verified business data, controlled booking operations and reliable customer communication.

| Review information | Details |
| --- | --- |
| Branch | `review/issa-fixes` |
| Implementation snapshot | [`ba07b05`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/commit/ba07b05e7a6352a0e20651e163d7df7a423cf973) |
| Automated verification | 334 / 334 passed (2026-12-07). |
| Release status | Review candidate — not production approved |

[Project overview](#what-the-project-does) · [Review branches](#review-branches) · [Architecture](#system-architecture) · [Getting started](#getting-started) · [Technical review](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/review/fatima-latest/docs/TECHNICAL_REVIEW.md)

## What the project does

AI WhatsApp Assistant is a multi-tenant conversational system for businesses that manage customer inquiries and appointments. It connects WhatsApp messaging to a Django backend, an AI agent, business rules and scheduling services. The aim is to turn natural-language requests into reliable, auditable actions rather than relying on the language model to invent booking results.

A typical conversation involves a customer asking about a service or availability, the backend retrieving relevant business data, and the assistant presenting a response. For booking changes, the latest review candidate adds explicit proposal and confirmation handling, with the backend responsible for validation and persistence.

## Review branches

| Version | Scope | Recorded automated verification |
| --- | --- | --- |
| [Original baseline](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/tree/archive/pre-qa-baseline) | Preserved Sprint 9 reference before integrated QA fixes | Not independently established |
| [Version A](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/tree/review/issa-fixes) | Integrated review fixes and pilot-readiness work | 334 / 334 passed |
| [Version B](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/tree/review/fatima-latest) | Extended booking, conversation and staff workspace development | 628 / 628 passed |

The branches are review snapshots, not three independently deployed products. `main` is intentionally outside this delivery. The original reference is the preserved pre-QA Sprint 9 baseline; its identity as the exact first live-tested snapshot has not been established.

## System architecture

This conceptual view highlights the review areas in the integrated candidate. It is not a verified call graph or a declaration that every reviewer comment is resolved.

```mermaid
flowchart TD
    U[WhatsApp customer] <--> W[WhatsApp integration]
    W --> Q[Redis and Celery workers]
    Q --> C[Conversation and message context]
    C --> A[AI agent and tool dispatch]
    A <--> L[OpenRouter]
    A --> B[Availability and booking services]
    B --> P[(PostgreSQL)]
    B <--> E[External calendar integration]
    A --> R[Reply formatting and fallback]
    R --> W
    S[Staff dashboard] --> P
```

Review focus: preserve the correct message context, validate availability before booking, format replies consistently and handle failures without misrepresenting booking outcomes.

### Interactive repository map

[![Architecture diagram](https://gitdiagram.com/diagram-badge.svg)](https://gitdiagram.com/fatimahammoud-dev/ai-whatsapp-assistant?utm_source=readme&utm_medium=badge)

[Explore the GitDiagram repository map](https://gitdiagram.com/fatimahammoud-dev/ai-whatsapp-assistant). The supplied export links to files on `main` and describes WhatsApp webhooks, tenant/staff models, message buffering, Celery, credentials, and booking/conversation models. It is an automatically generated **main-branch reference**, not a verified map of this review snapshot. The external diagram can change as the repository changes; the review-specific diagrams above are maintained in this README.

## Technology stack

| Layer | Technology / responsibility |
| --- | --- |
| Application | Python, Django |
| Persistence | PostgreSQL, Django ORM and migrations |
| Background processing | Redis and Celery workers |
| AI integration | OpenRouter; mock backend for isolated regression tests |
| Messaging | WhatsApp integration |
| Scheduling | Internal booking logic; Google and Outlook calendar integration paths |
| Staff interface | Django templates, CSS and JavaScript |
| Engineering tooling | Docker, pytest, Ruff, Black and GitHub Actions |

## Repository guide

| Area | Responsibility |
| --- | --- |
| `accounts/` | Account and staff-facing functionality |
| `bookings/` | Booking models, scheduling and lifecycle logic |
| `conversations/` | Conversation and message state |
| `integrations/` | Messaging, AI agent, tools and calendar integration |
| `tenants/` | Tenant configuration and business settings |
| `config/` | Django settings and routing |
| `templates/` | Server-rendered interfaces |
| `docs/` | Technical documentation where available |

Exact files and capabilities vary across review branches.

## What changed in Version A

Version A consolidates the earlier review-fix and Sprint 5–9 integration work into a separate branch for technical review. It provides the intermediate point between the preserved baseline and the extended development candidate.

| Review area | Intended improvement |
| --- | --- |
| Message handling | Preserve message objects and multiline content; route responses to the correct conversation |
| Tool dispatch | Pass the correct context and format customer-facing replies consistently |
| Availability | Handle empty results, invalid intervals and past appointment slots |
| Failure handling | Provide fallback responses and handle processing errors |
| Calendar validation | Revalidate availability and fail closed when configured external availability cannot be verified |
| Booking synchronization | Preserve a committed internal booking when external synchronization fails |

These are review targets associated with PRs #29 and #30, not a declaration that every review thread has been accepted. Review-item-level code inspection remains necessary.

## Verification

| Check | Result |
| --- | ---: |
| Collected test cases | 334 |
| Passed | 334 |
| Failed / errors / skipped | 0 / 0 / 0 |
| Verification date | December 7, 2026 |

The full pytest suite ran with fresh isolated PostgreSQL and Redis services, dummy credentials, an internal Docker network and a mock AI backend. This result applies to the recorded code snapshot; it does not establish production readiness or live integration success.


## Getting started

### 1. Choose this review snapshot

```bash
git clone --branch review/issa-fixes https://github.com/fatimahammoud-dev/ai-whatsapp-assistant.git
cd ai-whatsapp-assistant
```

For an existing clone, use a separate worktree or clean checkout. Do not switch a workspace that contains uncommitted development work.

### 2. Configure a separate development environment

- Install Git and Docker with Docker Compose support. Consult the existing project documentation for the branch-specific requirements.
- Review the environment template and configuration before starting services. Use disposable local credentials and a separate database and Redis instance. Never reuse an active production database or put live credentials in committed files.
- Use the existing project setup instructions below for the service names, environment variables, migrations and startup commands. The documentation update does not introduce a new deployment process.
- In a configured isolated test environment with development requirements installed, run `python -m pytest -q`. External providers should remain mocked or disconnected unless a live test has been explicitly authorized.

The original README for this branch is preserved at [the implementation snapshot](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/ba07b05e7a6352a0e20651e163d7df7a423cf973/README.md). Its contents are also retained below for setup reference.

## Security and known limitations

- The review delivery is not a production security certification. Secret scanning flagged CI values that did not match the inspected local and R5 configuration; complete historical usage is not established. Use test-only credentials in CI and review deployment secrets independently.
- Automated tests use controlled dependencies; live integration behavior, real provider availability, and production reliability require additional validation.
- The review fixes are subject to reviewer acceptance. Existing pull requests are not automatically resolved by this delivery.
- No production deployment or merge to `main` is part of the review-branch workflow.

## Review and documentation

- [Full technical review](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/review/fatima-latest/docs/TECHNICAL_REVIEW.md)
- [Sprint 5 review — PR #29](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/pull/29)
- [Sprint 6 review — PR #30](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/pull/30)
- [Repository and all branches](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/branches)

Suggested review order: Original baseline → Version A → Version B. Review the implementation differences, reproduce the tests in isolation, and validate real-world scenarios before release approval.

Real dashboard and conversation screenshots may be added after review using synthetic test data and redacted identifiers. This README does not contain simulated product screenshots.

---

## Existing project documentation

The following is the README content inherited from this branch before the documentation refresh. It is retained for existing setup and project instructions; historical status statements should be read in the context of the version and verification sections above.

<details>
<summary>Expand original project documentation and setup instructions</summary>

# AI WhatsApp Assistant

Backend service for an AI-powered WhatsApp booking assistant built with Python and Django.

## Local Development Setup

### Requirements

- Python 3.12+
- Git

### 1. Clone the repository

```bash
git clone https://github.com/fatimahammoud-dev/ai-whatsapp-assistant.git
cd ai-whatsapp-assistant

Backend service for an AI-powered WhatsApp booking assistant built with Python and Django.

## Project Overview

The project is being developed as a backend service for handling WhatsApp conversations and appointment-booking workflows.

The current implementation focuses on establishing a clean and reliable backend foundation before adding the WhatsApp and AI integrations.

## Current Development

The project currently includes:

- Django backend structure
- Development and production settings
- PostgreSQL database support
- Redis service
- Docker and Docker Compose setup
- Environment-based configuration
- GitHub Actions CI
- Ruff code quality checks
- Black formatting checks
- Automated tests with pytest
- Test coverage checks
- Docker build validation
- Codiff pull request workflow

## Requirements

For Docker-based development:

- Git
- Docker
- Docker Compose

For running the project without Docker:

- Python 3.12+
- PostgreSQL
- Redis

## Local Development Setup

### 1. Clone the repository

```bash
git clone <repository-url>
cd ai-whatsapp-assistant
```

### 2. Create the environment file

Copy the example environment file:

```bash
cp .env.example .env
```

On Windows PowerShell:

```powershell
Copy-Item .env.example .env
```

Then configure the required values inside `.env`.

Example:

```env
SECRET_KEY=your-secret-key
DEBUG=True
ALLOWED_HOSTS=localhost,127.0.0.1

POSTGRES_DB=ai_whatsapp_assistant
POSTGRES_USER=postgres
POSTGRES_PASSWORD=your-password

DATABASE_URL=postgresql://postgres:your-password@db:5432/ai_whatsapp_assistant
REDIS_URL=redis://redis:6379/0
DJANGO_SETTINGS_MODULE=config.settings.prod
```

Do not commit the `.env` file.

## Run with Docker

Build and start the services:

```bash
docker compose up --build
```

The application will be available at:

```text
http://localhost:8000
```

The Docker environment includes:

- Django application
- PostgreSQL
- Redis

## Database Migrations

Run migrations inside the application container:

```bash
docker compose exec app python manage.py migrate
```

## Django Admin

Create a superuser if needed:

```bash
docker compose exec app python manage.py createsuperuser
```

The Django admin panel is available at:

```text
http://localhost:8000/admin/
```

## Run Tests

```bash
pytest
```

Run tests with coverage:

```bash
pytest --cov=. --cov-report=term-missing --cov-fail-under=60
```

## Code Quality

Run Ruff:

```bash
ruff check .
```

Run Black formatting check:

```bash
black --check .
```

Run the Django system check:

```bash
python manage.py check
```

## Continuous Integration

GitHub Actions automatically runs on pull requests.

The CI pipeline contains three independent jobs:

- `quality` — Ruff and Black
- `test` — Django system checks and pytest with coverage
- `docker` — Docker image build validation

The jobs run independently so failures can be identified and rerun separately.

## Codiff

The project also uses the Codiff GitHub Action for pull requests.

Codiff generates a visual representation of code changes and relationships to make pull request reviews easier.

## Environment Variables

Sensitive configuration is stored in `.env` and is excluded from Git.

`.env.example` documents the required environment variables without containing real secrets.

## Project Status

The project is currently under active development.

The current phase focuses on infrastructure, backend architecture, authentication, models, automated testing, and preparation for the upcoming WhatsApp integration and asynchronous message processing.

</details>
