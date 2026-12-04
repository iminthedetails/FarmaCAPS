# Modelo lógico preliminar — SQLite

IDs internos inteiros ou UUID conforme ADR de implementação; usar FK explícitas, NOT NULL quando aplicável, CHECK para quantidades/estados, UNIQUE para chaves de negócio revisadas. Datas civis ISO `YYYY-MM-DD`; timestamps UTC com conversão local na UI. Nomes de tabelas em inglês, interface em português. Sem tabela de pacientes.

| Tabela | Campos centrais (além de PK) |
|---|---|
| users | username UNIQUE, display_name, password_hash, role, active, created_at |
| products | name, strength, presentation, category, base_unit, expiry_required, controlled_flag, min_stock nullable, target_stock nullable, active, location |
| conversions | product_id, package_label, units_per_package > 0, active |
| lots | product_id, lot_code, manufacturer, expiry_date nullable, expiry_status, received_at; fabricante/lote/validade confirmados ou pendência |
| opened_packages | lot_id, opened_at, opened_expiry nullable, expiry_rule_reference, location; identidade por embalagem |
| operations | request_key UNIQUE, request_fingerprint, type, reason_code, reason_note, actor_id, recorded_at, reversal_of UNIQUE nullable, source_ref |
| stock_entries | operation_id, lot_id, bucket, opened_package_id nullable, delta integer ≠ 0, original_quantity/conversion snapshot quando aplicável |
| stock_balances | lot_id, bucket, package_scope; quantity >=0; chave única por dimensão (usar chave não nula consistente para reserva) |
| inventory_sessions | status, started_by, approved_by, timestamps |
| inventory_lines | session_id, lot_id, bucket/package_scope, expected_qty, counted_qty, observed_version, adjustment_operation_id |
| replenishments | status, created_by, sent_at, closed_at, reference, cancellation_reason |
| replenishment_items | request_id, product_id, requested_qty >0 |
| receipts | replenishment_item_id, stock_entry_id UNIQUE, received_qty >0 |
| alerts | condition_key, cycle, kind, subject_id, severity, opened_at, last_seen_at, acknowledged_at/by, resolved_at |
| audit_events | event_type, actor_id nullable (sistema), timestamp, subject_type/id, correlation_id, safe_details |
| import_batches | source_sha256, parser_version, status, operator_id, created_at, committed_at |
| import_rows | batch_id, sheet_name, source_cell, raw_name, raw_expiry, review_status, resolved_product_id/lot_id nullable |
| settings | key UNIQUE, value, changed_by, changed_at |
| backup_runs | started_at, completed_at, status, verification_status, destination_alias, safe_error |

## Relacionamentos
```mermaid
erDiagram
    PRODUCTS ||--o{ LOTS : contains
    PRODUCTS ||--o{ CONVERSIONS : permits
    LOTS ||--o{ OPENED_PACKAGES : has
    USERS ||--o{ OPERATIONS : records
    OPERATIONS ||--|{ STOCK_ENTRIES : contains
    LOTS ||--o{ STOCK_ENTRIES : affects
    LOTS ||--o{ STOCK_BALANCES : projects
    REPLENISHMENTS ||--|{ REPLENISHMENT_ITEMS : requests
    PRODUCTS ||--o{ REPLENISHMENT_ITEMS : requested
    REPLENISHMENT_ITEMS ||--o{ RECEIPTS : fulfilled
    STOCK_ENTRIES ||--o| RECEIPTS : links
    INVENTORY_SESSIONS ||--o{ INVENTORY_LINES : counts
    IMPORT_BATCHES ||--o{ IMPORT_ROWS : stages
```

## Consistência
Ledger (`operations` + `stock_entries`) é a fonte de verdade. Projeção de saldos atualizada na mesma transação, reconciliável pela soma dos deltas. Estados físicos sugeridos: `SEALED`, `OPEN`, `QUARANTINE`, `AVAILABLE` para unidades não sujeitas a abertura. Vencimento é condição derivada, não movimento nem novo estado físico. Embalagem aberta tem ID individual e saldo máximo 1; transferência gera −1 na reserva e +1 em uso. Modelar quarentena preservando identidade e origem. Não permitir combinação inválida de estado/embalagem. Definir política de lotes sem código antes de implementar; não criar lote fictício operacional.

`BEGIN IMMEDIATE` (ou mecanismo equivalente comprovado) antes de consultar saldo em operação de escrita; UPDATE condicional com quantidade suficiente, CHECK e rollback completo em falha. Ativar FK em toda conexão antes de transação. Definir busy timeout e tratamento de bloqueio; não repetir mutação sem chave idempotente. Projeção e auditoria transacionais. Usar migrations Alembic e testes de upgrade; não usar `create_all` como upgrade de produção.

Índices iniciais: lotes por produto/validade; operações por data/tipo/autor; entradas por lote/operação; alertas ativos; itens de reposição por produto. Medir antes de otimizar.

Especificação não é DDL final. Na Fase 02, detalhar unicidades de lote, estados, nulabilidade, constraints de tipo SQLite, triggers de imutabilidade e invariantes entre tabelas, mais reconciliação, migration e testes. FK de histórico usa RESTRICT, sem cascata destrutiva. Não usar exclusão física de cadastros referenciados.
