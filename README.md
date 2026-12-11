# AI WhatsApp Assistant

**Extended development candidate** · Technical review snapshot

A multi-tenant AI-assisted WhatsApp messaging and appointment management system, designed around verified business data, controlled booking operations and reliable customer communication.

| Review information | Details |
| --- | --- |
| Branch | `review/fatima-latest` |
| Implementation snapshot | [`4d55dcc`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/commit/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb) |
| Automated verification | 628 / 628 passed (2026-12-09). |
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

The review candidate adds durable processing, explicit booking proposals, privacy safeguards and a staff workspace. The diagram below is a **functional component view** based on the known implementation areas, not a verified function-by-function call graph. Arrows show conceptual responsibilities; they do not establish exact call order.

```mermaid
flowchart TD
    U[WhatsApp customer] <--> M[Meta WhatsApp API]
    M <--> W[WhatsApp integration]
    W --> Q[Redis and Celery workers]
    Q --> X[Durable inbound processing]
    X --> A[AI agent and tool dispatcher]
    A <--> L[OpenRouter]
    A --> N[Conversation context and privacy]
    A --> B[Business rules and booking services]
    B --> V[Proposal and confirmation]
    V --> P[(PostgreSQL)]
    B --> O[Calendar sync outbox]
    O <--> C[External calendars]
    A --> H[Human handoff]
    H --> S[Staff workspace]
    S --> D[Django application]
    D --> P
    A --> R[Verified replies and outbound delivery]
    R --> W
```

### Implementation map

The following links are pinned to the reviewed implementation commit so reviewers can inspect the actual source without relying on an external diagram.

| Responsibility | Source entry points |
| --- | --- |
| WhatsApp ingress and processing | [`integrations/views.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/views.py) · [`integrations/tasks.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/tasks.py) · [`integrations/work.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/work.py) |
| AI and tool dispatch | [`integrations/agent/openrouter.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/agent/openrouter.py) · [`integrations/tools/dispatcher.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/tools/dispatcher.py) |
| Booking validation and proposals | [`integrations/booking_flow.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/booking_flow.py) · [`integrations/booking_proposals.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/booking_proposals.py) · [`bookings/schedule_management.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/bookings/schedule_management.py) |
| Booking lifecycle and group operations | [`bookings/lifecycle.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/bookings/lifecycle.py) · [`bookings/group_booking.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/bookings/group_booking.py) |
| External synchronization | [`integrations/calendar_sync.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/calendar_sync.py) · [`integrations/models.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/models.py) |
| Customer replies and delivery | [`integrations/customer_replies.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/customer_replies.py) · [`integrations/delivery.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/delivery.py) |
| Privacy and handoff | [`integrations/memory_privacy.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/integrations/memory_privacy.py) · [`conversations/handoff.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/conversations/handoff.py) |
| Staff workspace | [`accounts/phase_g.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/accounts/phase_g.py) · [`accounts/views.py`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/accounts/views.py) · [`templates/staff/phase_g.html`](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/templates/staff/phase_g.html) |

These source entry points are a navigation aid, not evidence that every runtime path has been validated.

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

## Core capabilities in Version B

| Area | Implementation and review scope |
| --- | --- |
| Appointment lifecycle | Create, retrieve, reschedule and cancel bookings; group booking support |
| Availability | Business hours, exceptions, notice periods, booking horizon and timezone-aware slot handling |
| Consent and proposals | Present concrete booking details, support defer/resume, and require approval for proposed actions |
| Conversation handling | Multilingual responses, contextual state, booking read safeguards and memory privacy |
| Reliability | Durable inbound/outbound processing, fallback responses and calendar synchronization outbox |
| Staff workspace | Dashboard, customer directory, configuration, scheduling controls and human handoff |
| Tenant boundaries | Tenant-scoped data access and configuration; regression coverage for selected isolation and policy scenarios |

These describe development areas present in the candidate. The automated suite does not certify every possible workflow or integration behavior.

## Example booking flow

```mermaid
flowchart TD
    A[Customer requests appointment] --> B[Resolve service and requested time]
    B --> C[Check availability and business policy]
    C -->|Unavailable| D[Explain and offer alternatives]
    C -->|Available| E[Present booking proposal]
    E --> F{Customer decision}
    F -->|Defer or clarify| G[Retain or update draft]
    G --> E
    F -->|Approve| H[Revalidate and persist booking]
    H --> I[Return verified outcome]
    H -. External sync if configured .-> J[Calendar synchronization]
```

The diagram illustrates the intended confirmation boundary, not every branch of the implementation. A proposed appointment is not a confirmed booking.

## Engineering decisions

- **Backend authority:** booking outcomes must follow validated business data and database results rather than unverified model output.
- **Explicit consent:** separate a proposed action from its execution, including when the customer interrupts or defers the conversation.
- **Timezone integrity:** preserve the selected local time and validate the corresponding timestamp.
- **Failure handling:** avoid presenting an unverified slot as available when a configured external calendar cannot be checked; handle pending synchronization separately from the internal booking result.
- **Durable work:** retain processing and delivery state so recoverable failures can be handled without relying entirely on a transient message buffer.
- **Tenant and privacy boundaries:** keep business data scoped to the intended tenant and limit unnecessary conversation information sent to the model.

## Verification and code quality

| Check | Recorded result |
| --- | ---: |
| Collected test cases | 628 |
| Passed | **628** |
| Failed | 0 |
| Errors | 0 |
| Skipped | 0 |
| Ruff pre-commit | Passed |
| Black pre-commit | Passed |
| Final regression date | December 9, 2026 |

The full suite ran against an exported staged snapshot in an isolated Docker environment with fresh PostgreSQL and Redis services, dummy credentials and the mock agent backend. The resulting implementation was committed with documentation-only changes after testing. The implementation commit is `4d55dcc`; subsequent README-only changes do not change the tested application code. The previously skipped same-day booking test passed in the final run, but its dependence on the remaining time window still merits a deterministic test design.

A cleanup pass added 100 localized `noqa` directives; subsequent repairs restored required pytest fixtures. The exceptions are reviewable technical debt, not evidence that every long line was rewritten. No live WhatsApp, OpenRouter, Google Calendar or Outlook verification was performed in this final run.

For the detailed review scope, regression history and limitations, see [Technical Review](docs/TECHNICAL_REVIEW.md).


## Getting started

### 1. Choose this review snapshot

```bash
git clone --branch review/fatima-latest https://github.com/fatimahammoud-dev/ai-whatsapp-assistant.git
cd ai-whatsapp-assistant
```

For an existing clone, use a separate worktree or clean checkout. Do not switch a workspace that contains uncommitted development work.

### 2. Configure a separate development environment

- Install Git and Docker with Docker Compose support. Consult the existing project documentation for the branch-specific requirements.
- Review the environment template and configuration before starting services. Use disposable local credentials and a separate database and Redis instance. Never reuse an active production database or put live credentials in committed files.
- Use the existing project setup instructions below for the service names, environment variables, migrations and startup commands. The documentation update does not introduce a new deployment process.
- In a configured isolated test environment with development requirements installed, run `python -m pytest -q`. External providers should remain mocked or disconnected unless a live test has been explicitly authorized.

The original README for this branch is preserved at [the implementation snapshot](https://github.com/fatimahammoud-dev/ai-whatsapp-assistant/blob/4d55dccc6ec069ff116a2253c4a166cb56d2fdfb/README.md). Its contents are also retained below for setup reference.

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
