"""Management command to dry-run or apply idempotent legacy ARION Broker import."""

import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from aplicativos.claro_pbroker.services.legacy_import import inspect_and_import_legacy_sqlite


class Command(BaseCommand):
    help = "Importa dados históricos (RECs e destinatários) do SQLite legado do ARION Broker com dry-run obrigatório."

    def add_arguments(self, parser):
        parser.add_argument(
            "--source",
            required=True,
            help="Caminho absoluto do arquivo db.sqlite3 legado (aberto em modo somente leitura).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Aplica efetivamente a importação (sem esta flag, executa exclusivamente dry-run).",
        )
        parser.add_argument(
            "--skip-email-configs",
            action="store_true",
            help="Não importa configurações de e-mail por projeto.",
        )
        parser.add_argument(
            "--allow-production-import",
            action="store_true",
            help="Confirmação explícita obrigatória caso executado em ARION_ENV=production.",
        )

    def handle(self, *args, **options):
        apply_flag = bool(options["apply"])
        if apply_flag and getattr(settings, "ARION_PRODUCTION", False) and not options["allow_production_import"]:
            raise CommandError(
                "Importação em produção bloqueada por segurança. Execute dry-run primeiro e utilize --allow-production-import somente após autorização."
            )

        try:
            report = inspect_and_import_legacy_sqlite(
                options["source"],
                apply=apply_flag,
                import_email_configs=not options["skip_email_configs"],
            )
        except (FileNotFoundError, ValueError) as exc:
            raise CommandError(str(exc)) from None

        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
        if not apply_flag:
            self.stdout.write(
                self.style.WARNING(
                    "DRY-RUN concluído: nenhum registro foi gravado. Use --apply somente em banco autorizado."
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Importação histórica concluída: {report['recs_created']} REC(s) criada(s), "
                    f"{report['recs_already_present']} já existente(s), 0 automações disparadas."
                )
            )
