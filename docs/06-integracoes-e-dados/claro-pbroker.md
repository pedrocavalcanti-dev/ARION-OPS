# Integração Claro PBroker (Release 1.4.3)

Integração nativa do **ARION OPS** (consolidada e homologada em operação real na release **1.4.3**) responsável por substituir definitivamente, de forma segura, auditável e assíncrona, as automações anteriormente executadas no sistema legado **ARION Broker**.

> **Importante:** Em uma instalação nova ou durante deploy, a integração **Claro PBroker** permanece **desabilitada para operações externas reais** (`enabled=False`, `simulation_mode=True`, `allow_real_external=False`, `operation_mode="manual"`, `email_provider="simulated"`) até que o administrador cadastre as credenciais ServiceUp, Brevo e Portal Claro na Central de Integrações, valide as conexões e ative explicitamente a operação real. Registros simulados nunca podem disparar operações reais, mesmo após ativação posterior da integração. **Nunca mantenha o Broker legado ou o ambiente DEV realizando disparos reais simultaneamente à produção.**

---

## 1. Arquitetura Claro PBroker

O módulo reside em `arion_geo/aplicativos/claro_pbroker/` e reaproveita integralmente a infraestrutura oficial do ARION OPS sem duplicar serviços:

- **Central de Integrações (`integracoes.Integration`):** utiliza a chave `claro_pbroker`, armazenando credenciais protegidas via `get_secret_protector()` (DPAPI no Windows), estado de disponibilidade, latência, último teste, última falha sanitizada e configurações tipadas (sem segredos no JSON).
- **Histórico e estado de sincronização:** reutiliza `IntegrationRun` (`TEST`, `CLARO_COLLECT`, `CLARO_REGISTER`, `CLARO_CYCLE`), `IntegrationSyncState(key="claro_pbroker")` e `IntegrationLease(key="claro_pbroker")`.
- **Worker independente (`integration_worker`):** elimina o `APScheduler` in-process do legado; suporta execução integrada ao worker principal ou isolada com `--claro-pbroker-only`.
- **OTRS somente leitura via ServiceUp API (`ServiceUpClient.find_pbroker_tickets`):** substitui 100% o scraping Playwright legado (`otrs_scraper.py`) e elimina o acesso direto ao MySQL remoto do OTRS, correlacionando chamados de forma inequívoca por identificador único de operação (`PBK-<rec>-...`), número exato da REC, designação operadora e janela temporal com tolerância de `±2 min` (UTC interno, exibição `America/Sao_Paulo`).
- **Registro confiável na Claro (`POST /api/tickets/edit/`):** desempacota o envelope `{"ticket": {...}}` de `GET /api/tickets/{num_recup}`, preserva integralmente os campos atuais da SPA (`item_rec`, `iten_rec=num_bilhete_item_ot`, `data_retroativa`, `dh_registro_operadora`, `empresa_nome`, `operador`, `cf_tm`, `lp`, `desig`, `razao_social`), renova Bearer Token em 401, registra diagnóstico sanitizado em erros HTTP e só confirma **Confirmado pelo ARION OPS** após releitura verificar o mesmo `Ticket#`.
- **RBAC granular e Data Scope:** 13 permissões integradas a `configuracoes/access_control.py` (`access_pbroker_panel`, `view_pbroker_recs`, `assign_pbroker_recs`, `collect_pbroker_recs`, `send_pbroker_email`, `resend_pbroker_email`, `link_pbroker_ticket`, `register_pbroker_claro`, `reprocess_pbroker_recs`, `operate_pbroker_recs`, `discard_pbroker_recs`, `manage_pbroker_config`, `view_pbroker_audit`) e isolamento backend por interseção `Operadora=CLARO ∩ Projetos permitidos`.
- **Autonomia e controles manuais:** suporta os 5 projetos em operação automática (`Banco do Brasil`, `Caixa Econômica`, `Correios`, `Carrefour` e `Diversos`, padrão `atendimento@grupoarion.com.br` com cópia `nocatacado@grupoarion.com.br`), atualiza automaticamente RECs quando a Claro corrige a designação (com histórico do valor anterior), diferencia **Confirmado pelo ARION OPS**, **Registrado previamente na origem** e **Divergência OTRS × Claro** (sem sobrescrever conflitos), e disponibiliza ações manuais auditadas de reenvio (com permissão específica, justificativa e pré-verificação OTRS/Claro), busca OTRS, reprocessamento de registro Claro e vínculo manual.
- **Auditoria:** todas as ações operacionais, falhas, transições, classificações, envios, reenvios e cancelamentos são registrados em `ClaroPBrokerEvent` e `AuditEvent` (`AuditService.record`) com sanitização automática de metadados. Responsável da automação exibido como `ARION OPS — Automação`.

---

## 2. Fluxo Operacional

```mermaid
flowchart TD
A[Coleta Portal Claro] --> B[Normalizacao Canonica]
B --> C{Ja possui chamado Claro}
C -->|Sim| END[Registrado sem e-mail]
C -->|Nao| D[Aprovacao ou Fila de Envio]
D --> E[E-mail Oficial HTML e OTRS RO]
E --> F[Registro Claro e Confirmacao]
F --> END
```

### Garantias anti-bug em relação ao ARION Broker legado

1. **Zero e-mail duplicado em REC já registrada:** se uma REC nova já chegar da Claro com `chamado_operadora` preenchido, é persistida diretamente como `REGISTERED` e nunca dispara e-mail.
2. **Revisão real para `Diversos` e dados incompletos:** clientes não mapeados ou sem designação/BL caem em `AWAITING_CONFIRMATION`.
3. **Sem fallback pessoal hardcoded:** destinatários são configurados exclusivamente por projeto em `ClaroPBrokerEmailConfig`; ausência de destinatário bloqueia o envio com segurança.
4. **Sem exclusão física:** o descarte/cancelamento é lógico (`DISCARDED`), exige justificativa obrigatória, gera auditoria e preserva o `rec_id` para impedir recoleta.
5. **Reconciliação de ambiguidades:** múltiplos candidatos OTRS, timeout > 30 min, conflito de chamado na Claro, HTTP 422 ou falha pós-submissão nunca executam sobrescrita nem loop de retries — encaminham para `NEEDS_INTERVENTION`.

---

## 3. Configurações

Disponíveis na Central de Integrações em `/configuracoes/administracao/integracoes/claro-pbroker/` (abas **Visão geral**, **Configuração**, **Diagnóstico** e **Operação**):

- **Habilitar / desabilitar integração** e **pausar novas execuções** sem afetar CMDB, OTRS, GEO ou Web.
- **Modo de simulação** (`simulation_mode=True` padrão) e trava dupla **Autorizar operações externas reais** (`allow_real_external=False` padrão).
- **Modo operacional:** `manual` (exige aprovação humana) ou `automatic`.
- **Credenciais protegidas:** usuário e senha do Portal Claro criptografados antes de gravar, nunca retornados ao frontend.
- **Intervalo de coleta**, **timeout**, **máximo de tentativas**, **backoff base**, **concorrência** (padrão `1`) e **janela OTRS** (padrão `30 min`).
- **Provedor de e-mail e modelo oficial (1.1):**
  - Template oficial homologado do ARION Broker em `arion_geo/templates/claro_pbroker/emails/tratativa.html`, preservando layout, cores, tabelas, assunto padrão (`Abertura de Chamado - ...`) e identificadores lidos pelo OTRS, com escaping seguro e pré-visualização idêntica ao HTML enviado;
  - `simulated` (padrão DEV: backend `locmem`, zero destinatários reais);
  - `smtp_custom` (SMTP dedicado preservando remetente/caixa monitorada do OTRS; senha lida exclusivamente via variável de ambiente `CLARO_PBROKER_SMTP_PASSWORD`);
  - `brevo_smtp` (reaproveita a integração Brevo SMTP do ARION OPS quando explicitamente autorizada).
- **Destinatários por projeto (`To` e `CC`)** + flags `Ativo` e `Envio automático`.

---

## 4. Segurança e Rotação de Credenciais Legadas

- **Nenhum segredo no Git ou no frontend:** `.env`, `db.sqlite3`, dumps, sessões, cookies e logs reais do repositório legado **não** foram copiados para o ARION OPS.
- **Zero vazamento em logs:** `ClaroPortalClient` nunca registra Bearer tokens, cookies, senhas ou header `Authorization`; `AuditService` sanitiza chaves sensíveis recursivamente.
- **Ação obrigatória de segurança no ambiente legado:** o estudo técnico identificou `.env` e `db.sqlite3` rastreados no histórico Git do repositório legado `ArionBroken1`. Antes de qualquer ativação real, rotacionar obrigatoriamente as seguintes categorias de credenciais (sem jamais reutilizar segredos do legado):
  1. **Credenciais do Portal Claro PBroker** (usuário/senha de automação).
  2. **Credenciais SMTP / App Password** utilizadas pelo envio de e-mails do Broker.
  3. **Credenciais de agente web OTRS** (deixam de ser utilizadas no ARION OPS e devem ser revogadas/rotacionadas).
  4. **Chave criptográfica Django (`SECRET_KEY`)** e eventuais credenciais de banco presentes no `.env` legado.
  5. **Senhas de contas administrativas** presentes no `db.sqlite3` legado (caso reutilizadas em outros sistemas).

---

## 5. Modelo de Dados

Tabela principal e auxiliares no MySQL/SQLite (`aplicativos/claro_pbroker/models.py`, migration `claro_pbroker.0001_initial`):

| Modelo | Responsabilidade |
|---|---|
| `ClaroPBrokerRecord` | Separa dados externos da Claro (`rec_id` único, `recovery_number`, `client_raw`, `claro_designation`, `operator_designation`, `symptom`, `operator_ticket_external`, datas do portal, `claro_payload_meta`) dos estados internos ARION OPS (`state`, `otrs_ticket_number`, `otrs_candidates`, `owner`, `attempts`, `next_attempt_at`, `email_operation_key`, `registration_operation_key`, `is_historical_import`). |
| `ClaroPBrokerProjectAlias` | Mapeamento configurável `cliente_normalizado → (project_code, canonical_project)` reutilizando nomes canônicos do ARION OPS (`ECT → Correios`, `CEF → Caixa Econômica`, `BCO BRASIL → Banco do Brasil`, `CARREFOUR → Carrefour`, fallback `Diversos`). |
| `ClaroPBrokerEmailConfig` | Destinatários (`To`) e `CC` configuráveis por projeto + controle de `auto_send_enabled`. |
| `ClaroPBrokerEmailDispatch` | Ledger imutável de cada tentativa de envio (`operation_id` único, destinatários efetivos, status `SENT`/`SIMULATED`/`FAILED`/`UNCERTAIN`/`BLOCKED`). |
| `ClaroPBrokerEvent` | Histórico append-only por REC (estado anterior/novo, ação, ator, justificativa, metadados sanitizados, vínculo com `IntegrationRun`). |
| `ClaroPBrokerJobRequest` | Fila persistente de solicitações assíncronas (`COLLECT`, `FULL_CYCLE`, `REPROCESS_RECORD`) consumida pelo `integration_worker`. |

---

## 6. Estados Operacionais

| Estado | Código | Descrição |
|---|---|---|
| Coletado | `COLLECTED` | REC recebida do Portal Claro aguardando triagem inicial. |
| Aguardando envio | `AWAITING_SEND` | REC validada e pronta para envio de solicitação de tratativa. |
| Aguardando confirmação | `AWAITING_CONFIRMATION` | Exige classificação/aprovação humana (modo manual, `Diversos` ou campos incompletos). |
| E-mail enviado | `EMAIL_SENT` | Solicitação enviada/simulada, iniciando rastreio OTRS. |
| Aguardando ticket OTRS | `AWAITING_OTRS_TICKET` | Consulta periódica somente leitura no OTRS dentro da janela configurada. |
| Ticket localizado | `TICKET_LOCATED` | Ticket OTRS único correlacionado. |
| Aguardando registro Claro | `AWAITING_CLARO_REGISTRATION` | Pronta para validação pré-submissão e registro no Portal Claro. |
| Registrando | `REGISTERING` | Estado transitório durante submissão controlada (recuperado para reconciliação se interrompido). |
| Registrado | `REGISTERED` | Confirmado na Claro via consulta posterior verificável ou detectado já registrado na origem. |
| Falha recuperável | `RECOVERABLE_FAILURE` | Erro transitório (HTTP 503, timeout pré-submissão, falha temporária) com backoff exponencial. |
| Necessita intervenção | `NEEDS_INTERVENTION` | HTTP 422, conflito de chamado na Claro, múltiplos candidatos OTRS, expiração da janela ou resultado indeterminado pós-submissão. |
| Cancelado / Descartado | `DISCARDED` | Encerramento lógico com justificativa obrigatória e auditoria (sem exclusão física). |

---

## 7. Worker e Isolamento

- Integrado ao comando existente `integration_worker` (`arion_geo/aplicativos/integracoes/management/commands/integration_worker.py`).
- Executa sob lease exclusivo `Lease("claro_pbroker")` com heartbeat periódico, completamente isolado dos leases `cmdb` e `otrs`.
- Nenhuma transação MySQL permanece aberta durante chamadas HTTP, SMTP ou Playwright.
- Em caso de reinicialização abrupta, `recover_interrupted_executions()` converte registros presos em `REGISTERING` para `NEEDS_INTERVENTION` (jamais reenviando automaticamente um `POST` potencialmente já efetivado) e libera jobs presos.
- Para executar exclusivamente o módulo em container/processo dedicado:
  ```bash
  python arion_geo/gerenciar.py integration_worker --claro-pbroker-only --interval 10
  ```

---

## 8. Procedimento de Homologação

1. Validar em MySQL 8.4: `gerenciar.py check`, `gerenciar.py makemigrations --check` e `gerenciar.py test aplicativos.claro_pbroker`.
2. Manter `simulation_mode=True` e executar um ciclo completo simulado pela interface (`/configuracoes/administracao/integracoes/claro-pbroker/?tab=operation` → **Enfileirar ciclo controlado**).
3. Validar RBAC e Data Scope com usuários de perfis distintos (Administrador, Gestor, Analista NOC, Consulta/Auditoria e grupo com escopo customizado sem `CLARO` ou restrito a um projeto).
4. Com autorização formal da coordenação:
   - Cadastrar credenciais rotacionadas do Portal Claro.
   - Executar **Testar conexão (somente leitura)** confirmando endpoints reais (`/api/login`, `/api/dashboard/total-recs`, `/api/tickets/{num_recup}`).
   - Validar se `GET /api/tickets/{num_recup}` entrega o sintoma completo (dispensando modal DOM).
   - Validar caixa monitorada OTRS com 1 envio piloto em modo `manual` e confirmar localização via `OTRSReadOnlyClient.find_pbroker_tickets(...)`.
   - Confirmar visualmente no Portal Claro o preenchimento exato dos 18 campos após registro piloto.

---

## 9. Procedimento de Migração dos Dados Legados

1. Confirmar a base legada autoritativa (no checkout inspecionado: `db.sqlite3` com **438 RECs** e **5 configurações de e-mail por projeto**; `db.sqlite33` contém 395 RECs 100% redundantes e é **rejeitado automaticamente** pelo importador).
2. Executar sempre o **dry-run obrigatório** primeiro:
   ```powershell
   .venv\Scripts\python.exe arion_geo\gerenciar.py importar_claro_pbroker_legado --source "C:\caminho\db.sqlite3"
   ```
3. Conferir contagens por status e projeto no JSON emitido.
4. Somente após autorização explícita e com o Worker pausado, aplicar a importação:
   ```powershell
   .venv\Scripts\python.exe arion_geo\gerenciar.py importar_claro_pbroker_legado --source "C:\caminho\db.sqlite3" --apply
   ```
   *(Em produção, exige adicionalmente `--allow-production-import`.)*
5. Todos os registros importados recebem `is_historical_import=True`, **não disparam e-mails**, **não escrevem na Claro** e **não entram na fila automática do Worker**, impedindo duplicidade na primeira coleta real.

---

## 10. Compatibilidade Linux e Docker (Sandbox e Usuário Não-Root)

- O código Python não utiliza bibliotecas específicas de Windows (nenhum COM, Outlook, PowerShell ou caminho rígido).
- `get_secret_protector()` usa `WindowsDPAPISecretProtector` no Windows e `FernetEnvSecretProtector` (chaveado por `ARION_CREDENTIAL_KEY`) em Linux/Docker; ciphertexts DPAPI nunca são portáveis entre máquinas e credenciais devem ser recadastradas com segurança no host Linux de destino.
- **Execução segura do Chromium em Linux/Docker (sem desativar proteções indiscriminadamente):**
  - `ClaroPortalClient` (`build_chromium_launch_args()`) mantém o **sandbox nativo do Chromium HABILITADO por padrão** — `--no-sandbox` **não** é passado automaticamente.
  - Executar o container do Worker sob **usuário não-root dedicado** (ex.: `USER pwuser` / `USER arion`, nunca `root`), com `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright` legível por esse usuário e sistema de arquivos restrito.
  - Habilitar o sandbox nativo no Docker usando perfil `seccomp` compatível com Chromium (ex.: `security_opt: ["seccomp=./deploy/linux/seccomp-chrome.json"]` ou user namespaces não privilegiados no kernel Linux), sem recorrer a `privileged: true` nem `--no-sandbox` global.
  - Configurar `init: true` (ou `tini`) para colher processos filhos do Chromium e `shm_size: "512m"` no `docker-compose.yml`, preservando `--disable-dev-shm-usage` apenas como guarda de memória compartilhada.
  - Somente em ambiente restrito de contingência temporária, caso o host Linux não permita user namespaces/seccomp de sandbox, existe opt-in explícito e auditável via `CLARO_PBROKER_CHROMIUM_DISABLE_SANDBOX=true` (desativado por padrão e acompanhado de alerta em log).
  - Isolar Playwright/Chromium apenas no container do Worker (`--claro-pbroker-only` ou worker unificado), mantendo o container Web leve, com `TZ=America/Sao_Paulo`, `ca-certificates` atualizados e limite de memória (`1.5g`–`2g`) com `max_concurrency=1`.

---

## 11. Plano de Ativação Gradual

| Fase | Configuração | Objetivo |
|---|---|---|
| **Fase 1 — Simulação** | `enabled=True`, `simulation_mode=True`, `allow_real_external=False`, `operation_mode="manual"` | Treinamento da equipe, validação de UI, filtros, RBAC e Data Scope. |
| **Fase 2 — Coleta Real + Envio Manual** | `simulation_mode=False`, `allow_real_external=True`, `operation_mode="manual"` | Coleta real no Portal Claro + aprovação humana individual antes de cada e-mail e registro. |
| **Fase 3 — Piloto Automático por Projeto** | `operation_mode="automatic"`, `auto_send_enabled=True` em **1 projeto** piloto (ex.: `BB`) | Monitoramento assistido de correlação OTRS RO e confirmação pós-registro por 48–72h. |
| **Fase 4 — Operação Plena** | `auto_send_enabled=True` nos projetos homologados (`Diversos` permanece sob confirmação humana) | Substituição completa do fluxo diário do ARION Broker. |

---

## 12. Plano de Rollback

1. Na Central de Integrações (`/configuracoes/administracao/integracoes/claro-pbroker/?tab=operation`), clicar em **Interromper novas execuções** (pausa imediata sem afetar CMDB, OTRS, GEO ou Web).
2. Opcionalmente desabilitar `enabled` e `allow_real_external` na aba **Configuração**.
3. Como as tabelas do Claro PBroker são 100% aditivas (`claro_pbroker_*`) e a integração nunca escreve no banco OTRS, nenhum outro módulo do ARION OPS é afetado.
4. Caso necessário retomar temporariamente o sistema legado durante incidente externo, verificar as RECs já em `EMAIL_SENT`/`REGISTERED` no ARION OPS para evitar abertura duplicada.

---

## 13. Critérios para Desligamento Definitivo do ARION Broker

O ARION Broker somente deverá ser oficialmente descontinuado quando **todos** os critérios abaixo forem atendidos:

1. Mínimo de **5 dias úteis** (ou 48–72h contínuas em pico operacional) executando coleta, e-mail, correlação OTRS RO e registro na Claro no ARION OPS sem regressões críticas ou duplicidades.
2. Taxa de correlação OTRS somente leitura validada (>= 99% nos projetos homologados) e tratamento comprovado de exceções humanas.
3. Importação final incremental e reconciliada de 100% das RECs históricas do banco produtivo autoritativo do Broker no MySQL do ARION OPS.
4. Rotação concluída de todas as credenciais expostas no histórico Git do Broker.
5. Backup frio (somente leitura, com hash SHA-256) do banco e logs do ARION Broker arquivado conforme política de retenção da empresa.
