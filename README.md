# Teamflow

[![CI](https://github.com/ylin1202/teamflow/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/ylin1202/teamflow/actions/workflows/ci.yml)

Teamflow is a full-stack, multi-tenant SaaS platform for team collaboration and project management. It is a **modular monolith with asynchronous workers**: one Django REST Framework codebase runs as the API server, as a Celery worker and as an outbox relay, next to a Next.js 16 (App Router) frontend with NextAuth. MySQL is the relational database, RabbitMQ the message broker, and Redis holds the distributed locks. The platform includes application-level tenant isolation, role-based access control, UUIDv7 primary keys, one-time plan purchases through Stripe Checkout (test mode) with plan limits, and webhook processing that combines a Redis lock with a database row lock.

## Highlights

* **Multi-Tenant Architecture**: Tenants share one database. Workspace endpoints check that the user is a member of the organization in the `X-Organization-ID` header and only return rows of that organization. Automated tests cover cross-tenant access.
* **Granular RBAC**: OWNER / ADMIN / MEMBER roles, checked by the API for every workspace endpoint, including rules against granting yourself or others a higher role.
* **Redis Lock + Database Row Lock**: Stripe webhooks are protected twice. A Redis lock with a unique token limits concurrent work, and a locked, re-checked `StripeEventLog` row guarantees that an event is applied once, even if the Redis lock expires.
* **Transactional Outbox**: Emails are stored in the same transaction as the data they belong to and published to RabbitMQ afterwards. An outage delays them but does not lose them (at-least-once delivery). Celery sends them, with up to 3 retries at a fixed 60-second delay.
* **Concurrency Tests**: 50 threads send the same Stripe event to the real endpoint with real MySQL and Redis. Other tests cover an expired lock, workers stopped with `SIGKILL`, and parallel requests at the plan limits.
* **k6 Benchmark**: With a simulated 800 ms email delay, moving the email out of the request lowered P95 latency by 87.8% and raised throughput 7.24 times (original code, median of 5 runs). The current design with the outbox reached -85.2% and 6.2 times (median of 3 runs). See [Measured results](#measured-results) for the conditions and raw data.
* **Stripe Billing & Plan Limits**: One-time plan purchases through Stripe Checkout in test mode, with project and member limits per plan.
* **UUIDv7 Primary Keys**: All application tables use time-ordered UUIDv7 keys, which suit B-Tree indexes better than random UUIDs and do not reveal row counts.
* **Kanban & Markdown Specs**: A task board with drag and drop, and project documents with a Markdown editor and preview, including tables.
* **Docker Compose**: MySQL, Redis, RabbitMQ, the API, the Celery worker, the outbox relay and the frontend start with one command.

## Tech Stack

| Layer | Technology | Purpose |
|-------|------------|---------|
| **Frontend** | Next.js 16 · React 19 · TypeScript 5 · Tailwind CSS 4 · Lucide React | User dashboard, Kanban board, and multi-tenant state management |
| **State & Auth** | Zustand 5 · NextAuth 4 (Google OAuth) · Axios Interceptor | Tenant context switching, OAuth route guarding, and automatic header injection |
| **Backend API** | Python 3.11 · Django 5.2 · Django REST Framework 3.17 · django-allauth | Core RESTful API, RBAC permission checks, and tenant-scoped viewsets |
| **Message Broker** | RabbitMQ 3 (Management) | Message broker (AMQP protocol) |
| **Tasks & Outbox** | Celery 5.6 · custom outbox relay | Asynchronous email delivery with retries, published from a transactional outbox |
| **Distributed Lock** | Redis 7 (Alpine) | Webhook lock per Stripe event (`lock:stripe_event:*`) |
| **Database** | MySQL 8.0 | Relational data, row locks, transactions, and the outbox table |
| **Payment Gateway** | Stripe API (Checkout & Webhooks) | One-time plan purchases, checkout sessions, and payment auditing |
| **Containers & CI** | Docker Compose · GitHub Actions | Local development, isolated test stack, and automated checks |

## System Architecture

The API, the Celery worker and the outbox relay are separate processes of the same Django project. They share its models and the MySQL database.

```
                          +------------------------------------------+
                          |       Client Browser (Next.js 16)        |
                          |------------------------------------------|
                          | • NextAuth Google OAuth & Middleware     |
                          | • Zustand Multi-Tenant Workspace Store   |
                          | • KanbanBoard & MarkdownSpecs Modules    |
                          +------------------------------------------+
                                                |
                                                |  X-Organization-ID
                                                v
+--------------------------+      +--------------------------+      +--------------------------+
|        Stripe API        |<---->|     Django API (DRF)     |----->|          Redis           |
|--------------------------|      |--------------------------|      |--------------------------|
| • Checkout Sessions      |      | • Tenant scope & RBAC    |      | • Lock per Stripe event  |
| • Webhook events         |      | • StripeWebhookService   |      |   (lock:stripe_event:*)  |
+--------------------------+      | • Quota checks           |      +--------------------------+
                                  | • Signal: new workspace  |
                                  +--------------------------+
                                                |
                                                |  data, event status and email task
                                                |  in one transaction
                                                v
                                  +--------------------------+
                                  |          MySQL           |
                                  |--------------------------|
                                  | • Tenant data (UUIDv7)   |
                                  | • saas_stripe_event_log  |
                                  | • saas_outbox_task       |
                                  +--------------------------+
                                                |
                                                |  unsent tasks
                                                v
                                  +--------------------------+
                                  |       Outbox Relay       |
                                  |--------------------------|
                                  | • run_outbox_relay       |
                                  | • Marks tasks as sent    |
                                  +--------------------------+
                                                |
                                                |  publish, wait for the confirm
                                                v
                                  +--------------------------+      +--------------------------+
                                  |         RabbitMQ         |----->|      Celery Worker       |
                                  |--------------------------|      |--------------------------|
                                  | • AMQP Broker (5672)     |      | • Invitation email       |
                                  | • Management (15672)     |      | • Welcome email          |
                                  +--------------------------+      +--------------------------+
```

The worker sends the emails over SMTP and reads the workspace for the welcome email from MySQL.

## Data Flow: Webhook Idempotency

Checkout sessions can only be created by an organization Owner. After payment completes, the backend verifies the signature via the Stripe webhook secret, then uses a Redis distributed lock combined with the `StripeEventLog` table so that an event upgrades a plan and queues its email only once. The welcome email is then sent asynchronously through the outbox and Celery.

An event is acknowledged with 200 only once it is `PROCESSED`. If another worker holds the lock, Stripe gets 409; if the Stripe API fails, the price is unknown or no organization matches the payment, the event is marked `FAILED` and Stripe gets 500. Stripe then delivers the event again. Events without a valid Stripe signature are always rejected, also in `DEBUG`.

Checkout only sells a higher plan than the current one. If two checkouts were open and the cheaper payment is handled last, the higher plan is kept and a warning is logged, because that payment may need a refund.

```
         Stripe Event Trigger (e.g. checkout.session.completed)
                                │
                                ▼
                   Stripe Signature Verification
                       (stripe.Webhook.construct_event)
                                │
                                ▼
                  Redis Distributed Lock Acquisition
                        (lock:stripe_event:<id>)
                                │
                                ▼
                 Event Idempotency & Replay Check
                (StripeEventLog row locked, status
                      already PROCESSED?)
                                │
                                ▼
                 MySQL 8.0 Subscription Update
             (Update Plan & Status, and store
              the email task in saas_outbox_task)
                                │
                                ▼
                 Outbox Relay (after the commit)
                                │
                                ▼
                     RabbitMQ (AMQP Protocol)
                                │
                                ▼
                     Celery Background Worker
                                │
                                ▼
                     Asynchronous Welcome Email
```

## Performance Benchmark & Async Decoupling

For high-latency third-party I/O (such as SMTP handshakes and email delivery), the system decouples this work from the synchronous HTTP request-response cycle by offloading it to Celery workers.

### Measured results

All numbers come from [`stress_test.js`](benchmarks/stress_test.js): 30 k6 virtual users posting to `/api/invitations/` for 20 seconds, on one Apple M3 Max with Docker Desktop. The web server is Django's development server, `runserver`, so they do not predict production capacity. Unless noted otherwise, values are medians and no request failed. Conditions, every single run and the limits are in [`benchmarks/README.md`](benchmarks/README.md).

**Original code, simulated delay of 800 ms.** The first test and its repetition with the same k6 load on commit `1495a74`. In the repetition, sync is that commit plus `time.sleep(0.8)` in the request; this is **not real SMTP**.

| Metric | First test: sync | First test: async | Change | Repeated: sync | Repeated: async | Change |
|---|---:|---:|---:|---:|---:|---:|
| Average latency | 836.73 ms | 73.20 ms | -91.3% | 853.59 ms | 74.85 ms | -91.2% |
| **P95 latency** | 856.99 ms | 111.20 ms | **-87.0%** | 880.16 ms | 107.24 ms | **-87.8%** |
| **Throughput** | 33.06 req/s | 242.43 req/s | **7.33x** | 33.04 req/s | 239.18 req/s | **7.24x** |
| Requests in 20 s | 690 | 4,868 | 7.05x | 673 | 4,804 | 7.14x |
| Successful requests | 100% | 100% | | 100% | 100% | |

* **First test**: a single result whose raw output and exact commit were not kept, so it cannot be verified. A `time.sleep(0.8)` left in the code suggests that its sync version also used a simulated delay.
* **Repeated**: medians of 5 runs per version. Script: [`run_original.py`](benchmarks/run_original.py), raw k6 JSON: [`original-1495a74`](benchmarks/results/original-1495a74).

Later commits check more on every invitation and are slower. In the same session `b3b33a7` reached 208.02 req/s; 5.8% of the throughput is the price of locking the Organization row, which keeps concurrent invitations within the member limit.

The next two groups compare later commits, 3 runs each, with [`run.py`](benchmarks/run.py). Here the worker also waits for the delay on every email, so do not compare them directly with the table above.

**Before and after the outbox, simulated delay of 800 ms** (`runserver`). The email is replaced by a `sleep`; this is **not real SMTP**.

| Version | Average | P95 | Throughput | P95 vs. sync | Throughput vs. sync | Time to clear the queue |
|---|---:|---:|---:|---:|---:|---:|
| Sync (`b3b33a7`) | 856.04 ms | 859.57 ms | 33.00 req/s | | | |
| Async, before the outbox (`b3b33a7`) | 87.00 ms | 113.57 ms | 217.76 req/s | -86.8% | 6.6x | 236 s |
| Async, with the outbox (`977a67b`) | 95.41 ms | 126.97 ms | 204.97 req/s | -85.2% | 6.2x | 222 s |

**Before and after the outbox, local SMTP test server with a 300 ms delay** (`runserver`). A real SMTP conversation, but not a real mail provider.

| Version | Average | P95 | Throughput | P95 vs. sync | Throughput vs. sync | Time to clear the queue |
|---|---:|---:|---:|---:|---:|---:|
| Sync (`b3b33a7`) | 336.85 ms | 355.78 ms | 77.16 req/s | | | |
| Async, before the outbox (`b3b33a7`) | 86.55 ms | 113.21 ms | 218.42 req/s | -68.2% | 2.8x | 82 s |
| Async, with the outbox (`977a67b`) | 101.86 ms | 138.06 ms | 196.39 req/s | -61.2% | 2.5x | 72 s |

Raw data: [`before-outbox`](benchmarks/results/before-outbox) (commit `b3b33a7`, sync and async) and [`after-outbox`](benchmarks/results/after-outbox) (commit `977a67b`, async only, compared with the sync runs of `b3b33a7`).

The improvement depends mainly on how slow the email is. Async makes the API respond sooner, not the emails arrive sooner: the worker still needs the time in the last column to finish after the load stops.

### Distributed Concurrency Protection & Idempotency Validation (Stripe Webhook Concurrency Guard)

To defend against race conditions caused by payment gateway retries and transient network failures, the system combines a **Redis distributed lock (60s TTL)** with a **`StripeEventLog`** database status check:

* **Test**: [`test_concurrency.py`](backend/core/test_concurrency.py) sends the same signed event from 50 threads, released together by a barrier, to the real webhook endpoint with real MySQL and Redis. Raw output: [`webhook-50-threads.txt`](benchmarks/results/webhook-50-threads.txt).
* **Results**:
  * **Redis lock**: While 1 request holds the lock and is still working, the other 49 are refused with 409, so Stripe retries them. Once the event is processed, retries get 200.
  * **Database guarantee**: With the Redis lock disabled for all 50 threads, the event is still applied once.
  * In both cases there is exactly 1 `StripeEventLog` row, 1 plan upgrade and 1 welcome email task.
* The original code (`1495a74`) also sent only 1 welcome email in each of 10 rounds with 50 threads, but it relied on the Redis lock alone. Details and raw output: [`benchmarks/README.md`](benchmarks/README.md#webhook-with-50-threads-on-the-original-code).
* The same file covers a lock that expires during processing and workers stopped with `SIGKILL`.

## Core Engineering Highlights

### Distributed Payment Protection & Idempotency Design
* **Redis Distributed Lock**: A 60-second lock per event keeps concurrent deliveries from doing the same work. Its value is a unique token, and a Lua compare-and-delete releases it, so a worker never removes a lock that has passed to another one.
* **Database Guarantee**: The `StripeEventLog` row is locked with `select_for_update()` and its status is checked again in the same transaction as the upgrade. Even if the Redis lock expires, an event is applied once.
* **Transactional Safety**: The plan change, the event status and the welcome email task are committed together. The Stripe API is called before the transaction starts.

### Transactional Outbox (At-Least-Once Email)
* The invitation API and the webhook write the email task to `saas_outbox_task` in the same transaction as their data. They never contact RabbitMQ, so an outage does not affect them.
* `manage.py run_outbox_relay` publishes the tasks to RabbitMQ, where Celery picks them up. A task is marked as sent (`sent_at`) only after RabbitMQ confirms the message; otherwise it stays queued and is tried again.
* Sent tasks are deleted after 7 days, because they contain email addresses and invitation links. Unsent tasks are never deleted.
* Several relays can run at once: `select_for_update(skip_locked=True)` keeps two of them from taking the same task.
* Delivery is **at-least-once**, not exactly-once. If a relay dies after publishing but before saving `sent_at`, or a worker dies after sending but before acknowledging, the email is sent twice.

### UUIDv7 Time-Ordered Primary Key Architecture
* All application models, including the custom `User`, use `uuid6.uuid7()` as the default primary key — keeping the benefits of UUIDs (no visible row counts, no central counter) while new rows are added near the end of the B-Tree index instead of at random positions.

### Multi-Tenant Isolation Base
* Permission classes check the user's membership and role in the organization named by the `X-Organization-ID` header before a workspace view runs.
* `TenantBaseViewSet` then limits `get_queryset()` to that organization and assigns it in `perform_create()`. Serializers reject projects and assignees of other organizations.
* The isolation is enforced by the application, not by the database. [`test_permissions.py`](backend/core/test_permissions.py) checks reads, writes and references across tenants.

### Quota Limits & Tiered Plan Management
* Free Tier: up to 5 projects, 3 team members.
* Pro Plan: up to 25 projects, unlimited members.
* Enterprise Plan: up to 150 projects, unlimited members.
* Quota limits are enforced when creating projects and sending invitations. The organization row is locked while counting, so concurrent requests cannot exceed the plan.

## Repository Structure

```
├── .github/workflows/ci.yml              # Backend tests, frontend lint, types and build
├── backend/                              # Django backend (API, worker and relay)
│   ├── config/                           # Project configuration module
│   │   ├── __init__.py
│   │   ├── asgi.py                       # ASGI entry point
│   │   ├── celery.py                     # Celery app init & task discovery
│   │   ├── settings.py                   # Global settings
│   │   ├── urls.py                       # Root URL routing
│   │   └── wsgi.py                       # WSGI entry point
│   ├── core/                             # SaaS core business logic
│   │   ├── management/commands/
│   │   │   └── run_outbox_relay.py       # Publishes queued tasks, purges sent ones
│   │   ├── migrations/                   # Database migrations
│   │   ├── services/                     # Domain service layer
│   │   │   ├── outbox.py                 # Transactional outbox
│   │   │   └── stripe_service.py         # Stripe distributed lock & payment logic
│   │   ├── views/                        # API view layer
│   │   │   ├── __init__.py               # View exports
│   │   │   ├── auth.py                   # Google OAuth endpoints
│   │   │   ├── base.py                   # TenantBaseViewSet abstract base
│   │   │   ├── billing.py                # Stripe webhook, checkout & quota views
│   │   │   ├── organization.py           # Organization, member & invitation views
│   │   │   └── workspace.py              # Project, task & Markdown doc views
│   │   ├── __init__.py
│   │   ├── admin.py                      # Django Admin configuration
│   │   ├── apps.py                       # Core app config
│   │   ├── models.py                     # UUIDv7 tables, RBAC, StripeLog, etc.
│   │   ├── permissions.py                # Tenant & role permission gatekeepers
│   │   ├── serializers.py                # DRF serializers
│   │   ├── signals.py                    # Auto team creation signal on registration
│   │   ├── tasks.py                      # Invitation & welcome email Celery tasks
│   │   ├── test_concurrency.py           # Webhook and quota races, killed workers
│   │   ├── test_dispatch.py              # Outbox, RabbitMQ outage, task dispatch
│   │   ├── test_permissions.py           # RBAC and cross-tenant tests
│   │   ├── test_retry.py                 # Fixed 60-second email retry
│   │   ├── test_settings.py              # Safe settings defaults
│   │   ├── test_webhook.py               # Webhook locking and failure handling
│   │   ├── testing.py                    # Test helpers
│   │   └── tests.py                      # Quota and webhook basics
│   ├── .dockerignore                     # Backend Docker ignore file
│   ├── .env.example                      # Template for backend/.env
│   ├── .env                              # Backend environment variables (not committed)
│   ├── Dockerfile                        # Backend Docker build file
│   ├── manage.py                         # Django management script
│   └── requirements.txt                  # Python dependencies
├── frontend/                             # Next.js frontend application
│   ├── public/                           # Static assets
│   ├── src/
│   │   ├── app/                          # Next.js App Router
│   │   │   ├── api/auth/[...nextauth]/   # NextAuth OAuth route
│   │   │   │   └── route.ts              # NextAuth handler
│   │   │   ├── dashboard/                # Dashboard entry point
│   │   │   │   ├── billing/              # Plan & billing management page
│   │   │   │   │   └── page.tsx
│   │   │   │   ├── projects/[id]/        # Project Kanban & docs page
│   │   │   │   │   ├── components/       # KanbanBoard, MarkdownSpecs, MarkdownRenderer
│   │   │   │   │   └── page.tsx
│   │   │   │   ├── team/                 # Team members & invitations page
│   │   │   │   │   └── page.tsx
│   │   │   │   ├── layout.tsx            # Shared dashboard layout
│   │   │   │   └── page.tsx              # Dashboard homepage
│   │   │   ├── invite/accept/            # Invitation acceptance page
│   │   │   │   └── page.tsx
│   │   │   ├── login/                    # Login page
│   │   │   │   └── page.tsx
│   │   │   ├── globals.css               # Global stylesheet
│   │   │   ├── layout.tsx                # Root layout
│   │   │   └── page.tsx                  # Root path redirect page
│   │   ├── components/                   # Shared React components
│   │   │   ├── Header.tsx                # Top navigation bar
│   │   │   ├── LoadError.tsx             # Error message with a retry button
│   │   │   ├── OrgGate.tsx               # Waits for the workspace, resets pages on a switch
│   │   │   ├── OrgProvider.tsx           # Organization context provider
│   │   │   ├── OrgSwitcher.tsx           # Live workspace switcher
│   │   │   ├── Providers.tsx             # Global session & state provider
│   │   │   └── Sidebar.tsx               # Sidebar navigation
│   │   ├── hooks/
│   │   │   └── useLoad.ts                # Loads data with error state and retry
│   │   ├── lib/
│   │   │   ├── api.ts                    # Axios interceptors (injects X-Organization-ID)
│   │   │   ├── errors.ts                 # Error messages of the API
│   │   │   └── usage.ts                  # Plan and project usage request
│   │   ├── store/
│   │   │   └── useOrgStore.ts            # Zustand tenant state store
│   │   ├── types/                        # TypeScript type declarations
│   │   │   └── next-auth.d.ts            # NextAuth session extension types
│   │   └── middleware.ts                 # Route guard middleware
│   ├── .dockerignore                     # Frontend Docker ignore file
│   ├── .env.example                      # Template for frontend/.env.local
│   ├── .env.local                        # Frontend environment variables (not committed)
│   ├── .gitignore                        # Frontend Git ignore list
│   ├── Dockerfile                        # Frontend Docker build file
│   ├── eslint.config.mjs                 # ESLint configuration
│   ├── next.config.ts                    # Next.js build configuration
│   ├── package-lock.json                 # npm dependency lockfile
│   ├── package.json                      # Frontend dependencies
│   ├── postcss.config.mjs                # PostCSS / Tailwind config
│   ├── README.md                         # Frontend module notes
│   └── tsconfig.json                     # TypeScript configuration
├── benchmarks/                           # k6 benchmark, local SMTP server, raw results
├── docker-compose.yml                    # Container service orchestration
├── docker-compose.test.yml               # Isolated MySQL and Redis for the tests
├── .env.example                          # Template for .env
├── .env                                  # Variables for Docker Compose (not committed)
└── .gitignore                            # Root Git ignore list
```

## Services & Port Mappings

| Service | Container | Internal/External Port | Description |
|--------------------|----------------------|---------------|------|
| **frontend** | `saas_frontend` | `3000:3000` | Next.js 16 frontend web app |
| **web** | `saas_django` | `8000:8000` | Django REST Framework core API |
| **celery_worker** | `saas_celery` | (internal network) | Sends the emails in the background |
| **outbox_relay** | `saas_outbox_relay` | (internal network) | Publishes queued email tasks from MySQL to RabbitMQ |
| **rabbitmq** | `saas_rabbitmq` | `5672:5672` / `15672:15672` | RabbitMQ AMQP broker & web management console |
| **redis** | `saas_redis` | `6379:6379` | Distributed lock for Stripe webhooks |
| **db** | `saas_mysql` | `3306:3306` | MySQL 8.0 relational database (with health checks) |

## Quickstart

**Configure environment variables**

```
cp .env.example .env
cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env.local
```

Replace the `change-me` values. The API does not start without a private `SECRET_KEY` unless `DEBUG=True`. The two Stripe price IDs must also match the ones in `frontend/src/app/dashboard/billing/page.tsx`.

**Start all containers**
```
docker compose up -d --build
```

**Run database migrations**
```
docker compose exec web python manage.py migrate
```

**Run the backend tests** (isolated containers, real MySQL and Redis)
```
docker compose -f docker-compose.test.yml run --rm tests
docker compose -f docker-compose.test.yml down
```

[GitHub Actions](.github/workflows/ci.yml) runs the same command and the frontend lint, type check and production build on every pull request and on every push to `master`. It needs no secrets.

**Access service endpoints**

* Frontend web app: 3000
* Backend API server: 8000
* Django admin panel: 8000/admin
* RabbitMQ console: 15672

## RBAC Permissions

| Feature / Action | Owner | Admin | Member |
| :--- | :---: | :---: | :---: |
| **Purchase / checkout billing plans** | ✅ | ❌ | ❌ |
| **View subscription status & project quota usage** | ✅ | ✅ | ✅ |
| **Send team invitations** | ✅ | ✅ | ❌ |
| **Revoke unaccepted invitations** | ✅ | ✅ | ❌ |
| **Remove team members** | ✅ | ✅ | ❌ |
| **Change member roles** | ✅ | ✅ ¹ | ❌ |
| **Create new project** | ✅ | ✅ | ✅ |
| **View project list & details** | ✅ | ✅ | ✅ |
| **Edit project name & description** | ✅ | ✅ | ❌ |
| **Delete project** | ✅ | ✅ | ❌ |
| **Create Kanban task** | ✅ | ✅ | ✅ |
| **Edit task / drag to change status** | ✅ | ✅ | ✅ |
| **Delete Kanban task** | ✅ | ✅ | ❌ |
| **Create Markdown spec document** | ✅ | ✅ | ✅ |
| **Edit Markdown spec document** | ✅ | ✅ | ✅ |
| **Delete Markdown spec document** | ✅ | ✅ | ❌ |

¹ Only an Owner can grant the Owner role, by role change or invitation, or change another Owner. An Owner cannot be removed.

## Protocols & API Reference

### Auth & Organization

| Method | Endpoint | Description |
|--------|----------|------|
| `POST` | `/api/auth/google/` | Google OAuth login, returns a DRF token. |
| `GET` | `/api/organizations/me/` | Get all workspaces the current user belongs to. |
| `GET` | `/api/org-members/` | Get current workspace member list (requires `X-Organization-ID` header). |
| `PATCH` | `/api/org-members/{id}/` | Change a member's role (Owner/Admin only). |
| `DELETE` | `/api/org-members/{id}/` | Remove an organization member (Owner/Admin only). |
| `GET` | `/api/invitations/` | Get pending invitations for the current workspace. |
| `POST` | `/api/invitations/` | Send a workspace email invitation (auto-validates member quota). |
| `DELETE` | `/api/invitations/{id}/` | Revoke an unaccepted invitation. |
| `POST` | `/api/accept-invitation/` | Accept an invitation via token to join an organization. |

---

### Workspace (Projects & Collaboration Specs)

| Method | Endpoint | Description |
|---------|--------------|----------|
| `GET` | `/api/projects/` | Get organization project list (requires `X-Organization-ID` header). |
| `POST` | `/api/projects/` | Create a new project (auto-validates plan project quota). |
| `GET` | `/api/projects/{id}/` | Get a single project's details. |
| `PUT / PATCH` | `/api/projects/{id}/` | Edit project name & description (Owner/Admin only). |
| `DELETE` | `/api/projects/{id}/` | Delete a project (Owner/Admin only). |
| `GET` | `/api/tasks/?project_id=...` | Get the Kanban task list for a project. |
| `POST` | `/api/tasks/` | Create a Kanban task. |
| `PUT / PATCH` | `/api/tasks/{id}/` | Edit task title, description, status (`todo` / `in_progress` / `done`), or assignee. |
| `DELETE` | `/api/tasks/{id}/` | Delete a Kanban task (Owner/Admin only). |
| `GET` | `/api/documents/?project_id=...` | Get a project's Markdown spec document list. |
| `POST` | `/api/documents/` | Create a project Markdown spec document. |
| `GET` | `/api/documents/{id}/` | Get a single Markdown spec document's details. |
| `PUT / PATCH` | `/api/documents/{id}/` | Edit a Markdown spec document's title & content. |
| `DELETE` | `/api/documents/{id}/` | Delete a Markdown spec document (Owner/Admin only). |

---

### Billing & Stripe

| Method | Endpoint | Description |
|--------|----------|------|
| `POST` | `/api/billing/checkout/` | Create a Stripe one-time-purchase checkout session. |
| `GET` | `/api/billing/subscription/` | Get the current organization's plan tier (`FREE` / `PRO` / `ENTERPRISE`) and subscription status. |
| `GET` | `/api/billing/project-usage/` | Get the current organization's project quota and usage. |
| `POST` | `/webhooks/stripe/` | Receive Stripe webhook events (supports Redis distributed anti-concurrency lock and DB idempotency auditing). |

---

### API Documentation (OpenAPI / Swagger)

| Method | Endpoint | Description |
|--------|----------|------|
| `GET` | `/api/docs/swagger/` | Swagger UI interactive API documentation. |
| `GET` | `/api/docs/redoc/` | ReDoc API specification documentation. |
| `GET` | `/api/schema/` | OpenAPI 3.0 YAML / JSON schema file. |
