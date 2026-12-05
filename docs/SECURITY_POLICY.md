# FarmaCAPS — Política de segurança e autorização (04A)

Estado: proposta técnica para homologação, não implementação. Referência informada: `be7eb9f` (405 testes). Esta política detalha RF01, RF06, RF07, RF12, RF13, RF15, RN08–RN12, RN14, RN18 e RNF05 do SRS e BUSINESS_RULES. Em caso de conflito operacional, suspender a funcionalidade até validação institucional. Não substituir protocolos de enfermagem, de controlados ou registros oficiais.

## 1. Fronteiras de confiança

Aplicativo desktop offline, um PC Windows, SQLite local; nenhum serviço de rede, paciente ou receita. A UI é entrada não confiável; o núcleo de aplicação resolve a identidade e verifica autorização a cada caso de uso. Código interno, engine, repositórios e rotinas com Session são infraestrutura confiável, não APIs de UI. O processo Python não é sandbox: quem pode executar código arbitrário no processo ou editar o arquivo SQLite pode contornar a política. NTFS, conta Windows sem administração, proteção física, backup segregado e, se autorizado, criptografia de disco são controles complementares. Não alegar que o aplicativo controla o administrador do Windows. Aplicar negação por padrão; sem hierarquia implícita de perfis.

## 2. Matriz de permissões proposta

C = NURSING_COORDINATOR; T = NURSING_TECHNICIAN; L = READ_ONLY; A = TECHNICAL_ADMIN. S = permitido no escopo indicado; N = negado. Toda permissão exige conta ativa e sessão válida; restrições específicas continuam aplicáveis. READ_ONLY é opcional; não é perfil de dispensação. A não herda atribuições de C.

| Ação | C | T | L | A |
|---|---|---|---|---|
| Consultar catálogo, estoque, inventários e pedidos | S | S | S | N |
| Consultar FEFO, alertas, sugestões e indicadores | S | S | S | N |
| Criar produto, conversão; alterar parâmetros ou identidade | S | N | N | N |
| Criar lote real para entrada | S | S | N | N |
| Entrada comum, consumo interno, dispensação agregada | S | S | N | N |
| Transferência, devolução, perda, dano e descarte | S | N | N | N |
| Estorno integral com justificativa | S | N | N | N |
| Abrir inventário e registrar contagem | S | S | N | N |
| Aprovar ou cancelar inventário | S | N | N | N |
| Criar, encaminhar ou cancelar pedido | S | N | N | N |
| Receber itens de pedido encaminhado | S | S | N | N |
| Exportar relatório operacional (futuro) | S | N | N | N |
| Consultar auditoria operacional (futuro) | S | N | N | N |
| Administrar contas, consultar auditoria de segurança | N | N | N | S |
| Backup, verificação e recuperação autorizada (futuro) | N | N | N | S |
| Alterar própria senha, sair ou bloquear sessão | S | S | S | S |

INITIAL_INVENTORY, ADJUSTMENT_IN e ADJUSTMENT_OUT não podem ser atalhos de escrita na UI. Aprovação de inventário é a única origem ordinária autorizada de ajustes; fluxo de abertura inicial deverá ser definido e auditado. REVERSAL somente por reverse_movement. RECEIPT vinculada a pedido deve passar por receive_items, não por entrada avulsa que deixe pendência incorreta. Entradas avulsas são permitidas conforme origem real e fluxo institucional. Não inferir que toda entrada deveria ter pedido. Divergência do FEFO e procedimentos especiais seguem RN07/RN20, ainda pendentes. Coordenadora pode aprovar contagem própria no MVP proposto, pois a equipe é pequena; registrar autoria de contagem e aprovação; confirmar política de segregação com enfermagem. Nenhum usuário de aplicação pode apagar eventos ou contas.

## 3. Cobertura dos contratos existentes

- CatalogService: get_product/get_lot = consulta; create_product/create_conversion/update_product_operational_params/change_product_base_unit/reassign_lot_product = C; create_lot = C/T.
- StockService: get_lot_balance = consulta; register_movement = permissão por MovementType e origem; reverse_movement = C. Não autorizar register_movement apenas genericamente.
- InventoryService: get_inventory = consulta; open_inventory/record_count = C/T; approve_inventory/cancel_inventory = C.
- ReplenishmentService: get_request/get_pending_quantity = consulta; create_request/forward_request/cancel_request = C; receive_items = C/T.
- StockQueryService: get_lot_stock/get_product_stock/list_product_stock; FefoService.suggest_consumption; StockAlertService.list_alerts; ReplenishmentSuggestionService.list_suggestions; StockIndicatorService.get_report = consulta C/T/L.
- Métodos internos _register_movement_in_session, _get_pending_quantity_in_session, _list_product_stock_in_session e similares não são casos de uso públicos; só recebem contexto já validado, ligado à mesma transação. DTOs de leitura não contêm credenciais. Nenhuma nova API sem permissão declarada e teste de cobertura.

## 4. Credenciais (04B)

Usar argon2-cffi PasswordHasher com tipo Argon2id explícito; salt aleatório gerado pela biblioteca, PHC string, verificação e check_needs_rehash. Parâmetros propostos para medição: memory_cost=65536 KiB, time_cost=3, parallelism=1, hash_len=32, salt_len=16; não reduzir abaixo do piso OWASP de 19456 KiB, 2 iterações, 1 grau de paralelismo. Medir no PC alvo, limitar concorrência de KDF e tratar hash inválido de forma fechada. Sem hash artesanal, senha em texto claro, criptografia reversível ou pepper armazenado junto do banco. Rehash apenas após autenticação válida, com atualização condicional para não sobrescrever senha alterada em paralelo.

Senha única por pessoa: mínimo proposto 15 caracteres, máximo 128 caracteres Unicode e 512 bytes UTF-8, aceitar espaços, sem regras arbitrárias de composição, não truncar ou normalizar silenciosamente, rejeitar NUL, permitir colar. Verificar lista local versionada de senhas comuns/comprometidas quando disponível; sem consulta externa em produção. Não exigir troca periódica sem incidente; redefinição exige troca antes das demais ações. Username mantém contrato ASCII canônico de 3–64 caracteres do modelo; rejeitar entradas inválidas. Erro de login genérico, trabalho KDF comparável para conta inexistente/inativa, sem prometer tempo perfeitamente constante. Nunca expor senha/hash em logs, snapshots, exports ou exceções.

## 5. Provisionamento e usuários (04C)

Instalação nova: processo local explícito, interativo, autorizado pela instituição, apenas quando banco novo sem usuários nem histórico operacional; criar primeiro A em transação exclusiva de provisionamento, sem senha padrão, sem parâmetro de linha de comando contendo senha. A designado cria C/T/L após aprovação institucional; não trocar o próprio perfil nem conceder a si mesmo permissões operacionais. Separar contas de manutenção e operação. Não permitir desativar último A ativo ou último C ativo após provisionamento operacional; transações serializadas. Identidade persistente imutável, não reaproveitar username/ID; desativar sem excluir. Reset de terceiro com autorização e credencial temporária individual por canal institucional, obrigar troca e revogar sessões; nunca recuperar senha original. Perda de todas credenciais administrativas: processo institucional de recuperação presencial documentado, sem senha mestra, sem bypass na UI. Não implementar até definir fluxo seguro de recuperação. Atribuição de perfis é ato privilegiado auditado; risco residual de administrador conceder acesso indevido a outra conta deve ser tratado com controle institucional.

FC-011: normalizar created_at e novos timestamps para UTC consciente, serialização SQLite explícita, rejeitar valores inválidos. Não alterar históricos silenciosamente. Introduzir revisão de credencial/permissões ou mecanismo equivalente para revogação. Novos campos, restrições e eventos exigem migração explícita revisada.

## 6. Sessões locais (04D)

Um usuário autenticado por instância, sem opção lembrar senha. Identificador opaco aleatório (secrets, 32 bytes), estado privado em memória; não persistir token. Login novo encerra sessão anterior; logout, bloqueio, mudança de senha/perfil, desativação e reinício invalidam sessão. Inatividade proposta 5 min; duração absoluta proposta 8 h. Usar monotonic para prazo em processo, não relógio civil; não renovar por polling/alertas. Suspensão/retomada ou bloqueio do Windows deve bloquear a sessão; teste real pendente. Desbloqueio exige nova autenticação, não simples clique. Reautenticação recente proposta 5 min para estorno, aprovação de ajustes, mudança de perfil/reset e recuperação, vinculada ao usuário e operação; não autoriza por si só outra função.

Limitação de tentativas por conta e instalação, inclusive desconhecidas: proposta 5 falhas em 5 min, atraso progressivo até 60 s, com estado persistido e política de relógio explícita. Sem bloqueio permanente automático, sem sleeps bloqueando UI/transação. Não permitir reinício zerar limitação; considerar retrocesso do relógio e recuperação institucional, testar negação de serviço. KDF fora da transação longa; revalidar revisão/estado antes de concluir login. Não confiar em claims ou dataclasses de identidade fornecidas pela UI.

## 7. Integração de autorização (04E)

Cada caso de uso público recebe referência opaca à sessão, resolvida por componente confiável. Remover actor_id arbitrário do contrato exposto à UI; obter do usuário autenticado. Validar sessão, conta ativa, revisão, função e ação na mesma transação da escrita (BEGIN IMMEDIATE), antes de consulta de idempotência ou efeitos; leituras protegidas dentro de sua transação. Não criar flag bypass, usuário padrão ou fallback para actor_id legado. Rotinas internas de inventário/reposição propagam identidade validada da operação principal sem exigir permissão genérica de ajuste/recebimento e sem abrir outra transação. Verificar a revisão de sessão imediatamente antes de autorizar; definir ponto de linearização de logout concorrente, evitar permitir início de operação após revogação. Replay idempotente só para ator originalmente autorizado e ainda autorizado, sem nova gravação ou retorno de informação protegida a outro usuário. Prever testes de usuário desativado ou papel alterado durante fluxo. Nunca confiar em perfil informado no request.

Migração dos operadores: stock_movements.actor_id, audit_events.actor_id, inventory_sessions.opened_by_id/approved_by_id/cancelled_by_id, inventory_lines.counted_by_id, replenishment_requests.created_by_id/forwarded_by_id/cancelled_by_id devem referenciar users.id com RESTRICT (nulos apenas onde já permitidos). Revisar todos os campos, incluindo futuras tabelas. Inspecionar órfãos antes de migrar; não inventar contas para IDs antigos, não associar eventos a administrador automaticamente; recusar migração com órfãos e preservar banco original. Bases sintéticas de desenvolvimento podem ser recriadas, nunca dados institucionais. SQLite exige planejamento de rebuild/batch e preservação das 53 triggers: testar migração em cópia, integridade, FK, definição de triggers e rollback. Não alterar revisões publicadas. FC-019 permanece obrigatório antes de produção, incluindo verificação de schema/triggers esperadas; alembic check sozinho não basta.

## 8. Auditoria (04F)

Preservar audit_events existente (1:1 com movimento); criar trilha separada append-only para segurança e administração, e eventos operacionais de catálogo/inventário/pedidos sem movimento. Campos mínimos: tipo, UTC, identificador de evento, ator quando autenticado, alvo quando conhecido, resultado e código de motivo controlado; sem senha, hash, token, dados de pacientes, observações arbitrárias ou segredos. Falhas de login sem identidade autenticada não recebem ator fictício. Registrar login aceito/recusado, logout/bloqueio, revogação, alterações/reset de credenciais, criação/desativação/perfil, acessos negados e ações administrativas críticas. Mudanças de estado + auditoria de sucesso na mesma transação; falhas de segurança em transação separada após rollback, sem produzir sucesso falso. Se auditoria crítica indisponível, negar escrita/alteração privilegiada e login; logout/bloqueio nunca impedidos por falha de log. Limitar tempestades de eventos sem ocultar falhas relevantes; retenção institucional e backup. Preservar histórico, sem exclusão pela UI, sem prometer inviolabilidade contra administrador local.

## 9. Critérios de aceitação 04G

- Cobertura positiva e negativa de cada célula da matriz e de cada tipo de movimento, perfil desconhecido, sem sessão, sessão expirada/revogada, conta inativa, tentativa de forjar ator/perfil e chamadas sem UI.
- Senhas: salt distinto, hash Argon2id, limites e Unicode, PHC inválido, rehash, alteração concorrente, resposta genérica e limitação persistida.
- Provisionamento concorrente, reset, último administrador/coordenador, revogação por alteração de perfil, reinício, inatividade e suspensão.
- Transações: nenhum efeito após negação, auditoria atômica, replay permitido/negado, fluxos compostos sem bypass, concorrência de revogação, histórico e 53 triggers preservados.
- Migração vazia/legado com órfãos, FK RESTRICT, falha/rollback, validação de UTC e relógio, integridade SQLite. Testes anteriores devem continuar cobrindo invariantes; adaptar fixtures com usuários reais sintéticos, sem remover assertivas para obter aprovação.
- Sem dados reais, segredos ou usuários de produção nos testes. Ruff, mypy e pytest; testes Windows e benchmark KDF no hardware alvo antes de produção. Não considerar contagem de testes isoladamente como certificação.

## 10. Referências e decisões pendentes

OWASP Password Storage: https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html
OWASP Authentication: https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html
OWASP Authorization: https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html
OWASP Session Management: https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html
OWASP Logging: https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html
Referências web consultadas para princípios; recomendações de sessão web adaptadas ao processo local, não implementar cookies/HTTP/JWT. Parâmetros, matriz, reset, provisionamento, aprovação de contagem própria, exportação, prazos e política de backup são propostas locais a homologar. Sem autenticação implementada nesta fase. Próxima entrega 04B: componente de credenciais isolado, testes e dependência mínima; não expor app operacional antes da conclusão de 04E/04F/04G.
