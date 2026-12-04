[DATABASE.md](https://github.com/user-attachments/files/35842332/DATABASE.md)
# Banco de dados — estado no checkpoint 02C.4 e evolução prevista

Referência: `src/farmacaps/infrastructure/models.py`, `database.py` e `src/farmacaps/application/stock_service.py`. Esta documentação não autoriza execução nem substitui migrations. Não existem tabelas de pacientes.

## Esquema implementado

Todas as cinco tabelas usam a mesma `Base` declarativa, IDs internos inteiros e nomes em inglês. As FKs existentes usam `ON DELETE RESTRICT`. Categorias e unidades são atributos textuais dos produtos, não tabelas independentes.

| Tabela | Campos além da PK | Restrições centrais |
|---|---|---|
| products | name, strength, presentation, category, base_unit, expiry_required, controlled_flag, min_stock, target_stock, active, location | Nome/categoria/unidade não vazios; mínimo e alvo opcionais, inteiros não negativos; alvo >= mínimo quando ambos definidos |
| conversions | product_id, package_label, units_per_package, active | FK produto; fator inteiro positivo; UNIQUE(product_id, package_label) |
| lots | product_id, lot_code, manufacturer, expiry_date, expiry_status, received_at | FK produto; estado CONFIRMED exige data; UNKNOWN e NOT_APPLICABLE exigem data nula; índice produto/validade; unicidade parcial produto/lote/fabricante quando código e fabricante não nulos |
| stock_movements | operation_key, movement_type, actor_id, created_at, reason, document_reference, reversal_of_id | Chave de operação única; tipo controlado; ator inteiro positivo (ainda sem FK); justificativa obrigatória para ajustes, perdas, avarias, descarte por validade e estorno; referência de estorno exclusiva e única, sem autorreferência |
| stock_movement_items | movement_id, lot_id, quantity_delta | FKs movimento e lote; delta inteiro não zero; UNIQUE(movement_id, lot_id); índice por lote |

```mermaid
erDiagram
    PRODUCTS ||--o{ LOTS : contains
    PRODUCTS ||--o{ CONVERSIONS : permits
    STOCK_MOVEMENTS ||--o{ STOCK_MOVEMENT_ITEMS : contains
    LOTS ||--o{ STOCK_MOVEMENT_ITEMS : affects
    STOCK_MOVEMENTS o|--o| STOCK_MOVEMENTS : reverses
```

O banco permite cabeçalho sem itens; o serviço exige pelo menos um item. O diagrama representa cardinalidades físicas, não todas as invariantes de aplicação.

## Ledger e transações implementados

- Fonte de verdade: `stock_movements` + `stock_movement_items`. Não existem `operations`, `stock_entries` ou `stock_balances`. Nenhum saldo materializado ou campo de saldo editável.
- Saldo físico por lote: soma dos deltas assinados, incluindo lançamentos de estorno. Agregação em Python com inteiros de precisão arbitrária, evitando overflow intermediário do SUM do SQLite. O saldo projetado deve ficar entre zero e 2**63 - 1. Quantidades são inteiras não nulas e reversíveis (exclui -2**63); IDs são inteiros positivos representáveis. Avaliar desempenho antes de otimizar.
- `create_database_engine`: SQLite em arquivo local, FK ON e busy_timeout de 5000 ms por conexão física; isolamento explícito do driver, evento begin usa BEGIN ou BEGIN IMMEDIATE conforme opção de execução. WAL não habilitado pelo código.
- `StockService`: `get_lot_balance`, `register_movement`, `reverse_movement`. Escritas reservam o bloqueio antes da consulta de idempotência e saldo; validação e persistência na mesma transação. Bloqueios tratados com `DatabaseLockedError`; falhas revertem a operação. Confirmação só após commit.
- Chave `operation_key` fornecida pelo chamador. Repetição semanticamente igual retorna ID original, independentemente da ordem dos itens e de mudanças posteriores no saldo/validade; conteúdo diferente é rejeitado. Snapshot imutável dos itens protege a validação e persistência contra alterações da lista de origem.
- Entradas positivas; saídas negativas; estornos integrais únicos, gerados pelo serviço com os deltas inversos e referência à operação original. Não estornar outro estorno. A API comum não aceita REVERSAL.
- Datas de validade são civis, sem fuso na coluna; a data da unidade é calculada com `America/Sao_Paulo` (zoneinfo/tzdata). Timestamps seguem convenção UTC; SQLite não preserva automaticamente offsets. Validade inclusiva ainda depende de homologação.
- Consumo interno e dispensação consolidada exigem produto ativo, código de lote, validade conhecida e compatível com a exigência do produto, saldo suficiente e lote não vencido. Descarte por vencimento exige data confirmada anterior à data civil atual. Estoque físico não equivale a disponibilidade clínica; abertura/quarentena ainda não implementadas.

Tipos positivos: INITIAL_INVENTORY, RECEIPT, TRANSFER_IN, RETURN_IN, ADJUSTMENT_IN. Negativos: INTERNAL_CONSUMPTION, CONSOLIDATED_DISPENSING, TRANSFER_OUT, RETURN_OUT, LOSS, DAMAGE, EXPIRY_DISPOSAL, ADJUSTMENT_OUT. REVERSAL segue fluxo próprio.

## Garantias pendentes e decisões futuras

- FC-004: impedir alterações da unidade base após histórico e reassociação de lote a outro produto. Validar na gestão cadastral e proteger invariantes na persistência. Movimentações confirmadas não devem ser editadas/apagadas; ainda não existem triggers de imutabilidade. Acesso direto ao banco é risco residual.
- `actor_id` obrigatório, porém sem FK ou autenticação real. Criar usuários e vínculo referencial antes do uso real; autorização e auditoria transacional ainda pendentes.
- Proteger significado histórico de conversões quando houver conversão na entrada; registrar fator/quantidade original conforme RN02. Hoje os itens contêm apenas quantidade na unidade base.
- Estados físicos e controle de abertura exigem projeto próprio: separar reserva, aberto, quarentena e elegível. Não criar tabela de saldo por padrão. O ledger atual tem uma linha por lote por movimento; transferência interna entre estados exige revisão explícita do esquema e dos testes. Não adaptar silenciosamente o modelo existente.
- Migrações Alembic ainda ausentes. `Base.metadata.create_all` é empregado em testes, não como método de atualização em produção. Testar upgrades, constraints, recuperação e Windows antes de implantação.

## Entidades planejadas (não implementadas, nomes e campos provisórios)

| Entidade | Finalidade / campos previstos |
|---|---|
| users | username único, display_name, password_hash, role, active, created_at |
| opened_packages | lot_id, abertura, prazo efetivo, referência da regra, localização |
| inventory_sessions / inventory_lines | autor, aprovação, estado, timestamps, lote/estado, quantidade esperada/contada, controle de concorrência, ajuste associado |
| replenishments / replenishment_items | estado, autor, encaminhamento, encerramento, referência, cancelamento, produto e quantidade solicitada |
| receipts | item solicitado, vínculo com movimentação/item do ledger, quantidade recebida; cardinalidade a definir |
| alerts | condition_key, ciclo, tipo, entidade, severidade, abertura, última observação, ciência e resolução |
| audit_events | tipo, ator quando aplicável, instante, entidade, correlação e detalhes seguros |
| import_batches / import_rows | origem, hash, versão do parser, conferência e resolução por linha |
| settings | chave, valor, autor e instante da mudança |
| backup_runs | início/fim, resultado, verificação, destino autorizado e erro seguro |

Antes de implementar cada entidade, definir tipos, estados, FKs, constraints, integração transacional, permissões e testes. Os nomes acima são referências de planejamento, não DDL autorizado. Nenhuma tabela de pacientes ou receitas.
