# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "Django==5.2.20",
#   "wagtail==8.1.1",
#   "django-allauth==65.23.1",
#   "django-oscar==4.2.1",
#   "django-taggit==6.1.0",
#   "django-modelcluster==6.5.1",
#   "psycopg[binary]==3.3.10",
# ]
# ///
"""Compare stock and accelerated migrations on real, pinned application histories."""

import argparse
import gc
import os
import statistics
import subprocess
import sys
from collections import Counter
from contextlib import ExitStack, contextmanager, nullcontext
from importlib.metadata import version
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import django
from django.conf import settings
from django.db import connections, migrations, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ModelState

from djangocord.migrate import accelerated
from djangocord.migrate._eligibility import _model_supported, _supported
from djangocord.migrate._forward import _plain_field

CONTRIB = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "django.contrib.flatpages",
]
WAGTAIL = [
    "wagtail.contrib.forms",
    "wagtail.contrib.redirects",
    "wagtail.embeds",
    "wagtail.sites",
    "wagtail.users",
    "wagtail.snippets",
    "wagtail.documents",
    "wagtail.images",
    "wagtail.search",
    "wagtail.admin",
    "wagtail",
    "modelcluster",
    "taggit",
]
ALLAUTH = ["allauth", "allauth.account", "allauth.socialaccount", "allauth.mfa"]
OSCAR = [
    "oscar.apps.analytics.apps.AnalyticsConfig",
    "oscar.apps.checkout.apps.CheckoutConfig",
    "oscar.apps.address.apps.AddressConfig",
    "oscar.apps.shipping.apps.ShippingConfig",
    "oscar.apps.catalogue.apps.CatalogueConfig",
    "oscar.apps.catalogue.reviews.apps.CatalogueReviewsConfig",
    "oscar.apps.communication.apps.CommunicationConfig",
    "oscar.apps.partner.apps.PartnerConfig",
    "oscar.apps.basket.apps.BasketConfig",
    "oscar.apps.payment.apps.PaymentConfig",
    "oscar.apps.offer.apps.OfferConfig",
    "oscar.apps.order.apps.OrderConfig",
    "oscar.apps.customer.apps.CustomerConfig",
    "oscar.apps.search.apps.SearchConfig",
    "oscar.apps.voucher.apps.VoucherConfig",
    "oscar.apps.wishlists.apps.WishlistsConfig",
    "widget_tweaks",
    "haystack",
    "treebeard",
    "django_tables2",
]


# Each application set runs in a separate interpreter, with its own Django registry.
CASES = {
    "combined": ("combined", None),
    "wagtail-allauth": ("wagtail-allauth", None),
    "oscar": ("oscar", None),
    "wagtailcore-rollback": ("wagtail-allauth", "wagtailcore"),
    "catalogue-rollback": ("oscar", "catalogue"),
}


def configure(history, postgres):
    apps = list(CONTRIB)
    extra = {}
    if history != "oscar":
        apps.extend(WAGTAIL + ALLAUTH)
        extra.update(
            WAGTAIL_SITE_NAME="benchmark",
            WAGTAILADMIN_BASE_URL="http://example.invalid",
            MIDDLEWARE=["allauth.account.middleware.AccountMiddleware"],
        )
    if history != "wagtail-allauth":
        from oscar import defaults

        apps.extend(OSCAR)
        extra.update({k: v for k, v in vars(defaults).items() if k.startswith("OSCAR_")})
        extra["HAYSTACK_CONNECTIONS"] = {
            "default": {"ENGINE": "haystack.backends.simple_backend.SimpleEngine"}
        }
    database = {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
    if postgres:
        database = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": "djangocord_" + uuid4().hex,
            "HOST": os.environ["PGHOST"],
            "PORT": os.environ["PGPORT"],
            "USER": os.environ["PGUSER"],
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
        }
    settings.configure(
        INSTALLED_APPS=apps,
        DATABASES={"default": database},
        SECRET_KEY="benchmark-only",
        USE_TZ=True,
        SITE_ID=1,
        DEFAULT_AUTO_FIELD="django.db.models.AutoField",
        STATIC_URL="/static/",
        **extra,
    )
    django.setup()


@contextmanager
def trial():
    # Third-party data migrations can use the default alias. It must never be
    # the administrative connection, even when an operation raises.
    db = connections["default"]
    with ExitStack() as stack:
        if db.vendor == "postgresql":
            import psycopg
            from psycopg import sql

            admin = stack.enter_context(psycopg.connect(dbname="postgres", autocommit=True))
            name = sql.Identifier(db.settings_dict["NAME"])
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(name))
            stack.callback(admin.execute, sql.SQL("DROP DATABASE {}").format(name))
        try:
            yield db
        finally:
            if db.vendor == "sqlite" and db.connection is not None:
                db.connection.close()
            else:
                db.close()
            del connections["default"]


def snapshot(db, state):
    with db.cursor() as cursor:
        if db.vendor == "sqlite":
            cursor.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table','index') ORDER BY name"
            )
            schema = cursor.fetchall()
        else:
            cursor.execute("""
                SELECT table_name, column_name,
                       concat_ws(':', ordinal_position, udt_name, character_maximum_length,
                                 numeric_precision, numeric_scale, is_nullable, is_identity,
                                 column_default) FROM information_schema.columns
                  WHERE table_schema = 'public'
                UNION ALL
                SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'
                UNION ALL
                SELECT relname, conname, pg_get_constraintdef(c.oid)
                  FROM pg_constraint c JOIN pg_class ON conrelid = pg_class.oid
                  JOIN pg_namespace n ON n.oid = pg_class.relnamespace WHERE n.nspname = 'public'
                ORDER BY 1, 2, 3
            """)
            schema = cursor.fetchall()
        counts = []
        for table in sorted(db.introspection.table_names(cursor)):
            cursor.execute(f"SELECT count(*) FROM {db.ops.quote_name(table)}")
            counts.append((table, cursor.fetchone()[0]))
        cursor.execute("SELECT app, name FROM django_migrations ORDER BY id")
        records = cursor.fetchall()
    return {
        "schema": schema,
        "row counts": counts,
        "migration records": records,
        "models": sorted(model._meta.label for model in state.apps.get_models()),
    }


def census():
    loader = MigrationLoader(None, load=False)
    loader.load_disk()
    disk = loader.disk_migrations.values()
    declined = create_only = plain = 0
    reasons = Counter()
    allowed_options = {"db_table", "ordering", "verbose_name", "verbose_name_plural"}
    for migration in disk:
        ops = migration.operations
        declined += not _supported(ops)
        for op in ops:
            if not _supported([op]):
                reasons[type(op).__name__] += 1
            if type(op) is migrations.CreateModel and not _model_supported(op.bases, op.options):
                reasons["proxy" if op.options.get("proxy") else "inheritance"] += 1
        if len(ops) >= 3 and all(type(op) is migrations.CreateModel for op in ops):
            create_only += 1
            # This is a static upper bound. Runtime references and the cost
            # check still decide whether a batch is actually accelerated.
            plain += all(
                op.bases == (models.Model,)
                and not op.managers
                and op.options.keys() <= allowed_options
                and all(_plain_field(field) for _, field in op.fields)
                for op in ops
            )
    print(f"Disk migrations {len(disk)} | unsupported rollback operations in {declined} migrations")
    print(
        f"3+ CreateModel only {create_only} | plain candidates {plain} | {dict(sorted(reasons.items()))}"
    )


def measure(app, mode, profile):
    with trial() as db:
        executor = MigrationExecutor(db)
        leaves = executor.loader.graph.leaf_nodes()
        targets = [("fresh", leaves)]
        if app:
            graph = executor.loader.graph
            (leaf,) = graph.leaf_nodes(app)
            own = [key for key in graph.forwards_plan(leaf) if key[0] == app]
            if len(own) <= 12:
                raise RuntimeError(f"Cannot roll back 12 migrations of {app}")
            executor.migrate(leaves)
            targets = [("rollback", [own[-13]]), ("restore", leaves)]

        render = ModelState.render
        calls = 0

        def counting(model, apps):
            nonlocal calls
            calls += 1
            return render(model, apps)

        results = {}
        elapsed = 0.0
        scope = nullcontext() if mode == "stock" else accelerated(backend=mode, forward=not app)
        with scope as stats:
            for stage, target in targets:
                if app:
                    executor = MigrationExecutor(db)
                gc.collect()
                with patch.object(ModelState, "render", counting) if profile else nullcontext():
                    start = perf_counter()
                    state = executor.migrate(target)
                    elapsed += perf_counter() - start
                results[stage] = snapshot(db, state)
        return results, elapsed, calls, stats, len(executor.loader.graph.nodes)


def verify(reference, result, mode):
    for stage, expected in reference.items():
        for component, value in expected.items():
            if result[stage][component] != value:
                raise RuntimeError(f"{mode} differs from stock after {stage} in {component}")


def benchmark(case, app, rounds, database):
    modes = ["stock", "python", "rust"] if app else ["stock", "rust"]
    reference = None
    renders = {}
    for mode in modes:
        result, _, calls, stats, nodes = measure(app, mode, profile=True)
        if mode == "stock":
            reference = result
        else:
            verify(reference, result, mode)
            print(
                f"{mode} | plans {stats.plans} | fallbacks {stats.fallback_reasons} | "
                f"batches {stats.forward_creates} | models {stats.created_models} | "
                f"operations {stats.forward_operations} | joins {stats.forward_joins}",
                file=sys.stderr,
                flush=True,
            )
        renders[mode] = calls
    samples = {mode: [] for mode in modes}
    for index in range(rounds):
        for mode in reversed(modes) if index % 2 else modes:
            result, elapsed, _, _, _ = measure(app, mode, profile=False)
            verify(reference, result, mode)
            samples[mode].append(elapsed)
    counts = " -> ".join(str(len(s["migration records"])) for s in reference.values())
    print(
        f"{case} | records {counts} | schema, row counts, records and models match", file=sys.stderr
    )
    for mode in modes:
        times = samples[mode]
        print(f"{mode} rounds {[round(t, 3) for t in times]}", file=sys.stderr)
        print(
            f"| {case} | {database} | {nodes} | {mode} | {statistics.median(times):.3f} | "
            f"{renders[mode]} |",
            flush=True,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", choices=("sqlite", "postgres", "both"), default="sqlite")
    parser.add_argument("--rounds", type=int, default=3, help="unprofiled rounds per mode")
    parser.add_argument("--case", choices=["census", *CASES], help="default: run every case")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("use at least one round")
    if args.case != "census" and args.database != "sqlite":
        if os.getenv("DFM_TEST_POSTGRES") != "1" or not all(
            os.getenv(key) for key in ("PGHOST", "PGPORT", "PGUSER")
        ):
            parser.error(
                "set DFM_TEST_POSTGRES=1, PGHOST, PGPORT and PGUSER for a disposable server"
            )

    if args.case == "census":
        configure("combined", False)
        census()
        return
    if not args.case or args.database == "both":
        command = [sys.executable, __file__, "--rounds", str(args.rounds)]
        if not args.case:
            subprocess.run([*command, "--case", "census"], check=True)
        print("\n| History | Database | Graph nodes | Mode | Median (s) | Renders |", flush=True)
        print("| --- | --- | ---: | --- | ---: | ---: |", flush=True)
        databases = ["sqlite", "postgres"] if args.database == "both" else [args.database]
        for db in databases:
            for case in [args.case] if args.case else CASES:
                subprocess.run([*command, "--case", case, "--database", db], check=True)
        return

    history, app = CASES[args.case]
    configure(history, args.database == "postgres")
    packages = ("Django", "djangocord", "wagtail", "django-allauth", "django-oscar")
    print(args.case, args.database, *(f"{p}={version(p)}" for p in packages), file=sys.stderr)
    benchmark(args.case, app, args.rounds, args.database)


if __name__ == "__main__":
    main()
