"""OTRS queues that back the operational ticket scopes in the Cockpit."""

NOC_QUEUE_NAME = "NOC - ATACADO"
TRIAGE_QUEUE_NAME = "NOC - TRIAGEM"
NOC_QUEUE_NAMES = (NOC_QUEUE_NAME, TRIAGE_QUEUE_NAME)
# An older Atacado-only history must never imply coverage of both queues.
NOC_HISTORY_SCOPE = "|".join(NOC_QUEUE_NAMES)
CANCELLATION_REQUEST_QUEUE_NAME = "NOC - CANCELAMENTOS NGO"
EQUIPMENT_REMOVAL_QUEUE_NAME = "NOC - RETIRA EQUIPAMENTO"
# The source KPI profile stores the real queue name with an en dash.
PAYMENT_PENDING_QUEUE_NAME = "NOC \u2013 PENDENTE PAGAMENTO"

CANCELLATION_QUEUE_NAMES = (
    CANCELLATION_REQUEST_QUEUE_NAME,
    EQUIPMENT_REMOVAL_QUEUE_NAME,
    PAYMENT_PENDING_QUEUE_NAME,
)

COCKPIT_QUEUE_NAMES = (*NOC_QUEUE_NAMES, *CANCELLATION_QUEUE_NAMES)

# Confirmed official QueueIDs in ServiceUp / OTRS for the five monitored queues.
KNOWN_QUEUE_IDS = {
    NOC_QUEUE_NAME: 107,
    TRIAGE_QUEUE_NAME: 181,
    CANCELLATION_REQUEST_QUEUE_NAME: 164,
    EQUIPMENT_REMOVAL_QUEUE_NAME: 165,
    PAYMENT_PENDING_QUEUE_NAME: 168,
}
KNOWN_QUEUE_NAMES_BY_ID = {queue_id: name for name, queue_id in KNOWN_QUEUE_IDS.items()}

# These criteria were read from the OTRS KPI definitions (kpi.search), not
# inferred from ticket titles. Treatment shares the request queue and is
# separated by the saved profile's StateIDs.
CANCELLATION_REQUEST_STATES = ("em atendimento",)
CANCELLATION_TREATMENT_STATES = (
    "agendado",
    "pendente aprova\u00e7\u00e3o",
    "pendente cliente endere\u00e7o n\u00e3o localizado",
    "pendente cliente local fechado",
    "Pendente",
    "pendente operadora",
    "pendente outros",
)
CANCELLATION_PROFILE_ACTIVE_STATES = (
    "agendado",
    "merged",
    "aguardando aprova\u00e7\u00e3o do gestor",
    "aguardando aprova\u00e7\u00e3o do solicitante",
    "em atendimento",
    "new",
    "pendente aprova\u00e7\u00e3o",
    "pendente cliente endere\u00e7o n\u00e3o localizado",
    "pendente cliente local fechado",
    "Pendente",
    "pendente operadora",
    "pendente outros",
    "Projeto Especial",
)

# Explicit old spelling retained for mirrors populated before the real source
# queue's punctuation was verified. New syncs always resolve the exact source
# queue name above.
PAYMENT_PENDING_QUEUE_ALIASES = (PAYMENT_PENDING_QUEUE_NAME, "NOC - PENDENTE PAGAMENTO")
ALL_CANCELLATION_QUEUE_ALIASES = (
    CANCELLATION_REQUEST_QUEUE_NAME,
    EQUIPMENT_REMOVAL_QUEUE_NAME,
    *PAYMENT_PENDING_QUEUE_ALIASES,
)


def queue_signature(queue_names=COCKPIT_QUEUE_NAMES):
    return "|".join(queue_names)

