[ARCHITECTURE.md](https://github.com/user-attachments/files/35842351/ARCHITECTURE.md)
# Arquitetura — decisões e estado no checkpoint 02C.4
Monólito modular Python desktop. Fluxo Qt Widgets → casos de uso → domínio e portas → adaptadores SQLite/SQLAlchemy. Sem servidor ou rede. Dependências apontam para o domínio; evitar abstrações sem caso de uso. Transações gerenciadas pela aplicação; o saldo físico é derivado do ledger, sem projeção persistida. Auditoria transacional é requisito futuro. Interface não manipula saldo.

## Decisões iniciais (ADRs resumidas)
- ADR01: desktop offline em um PC; reconsiderar só se uso multiestação for autorizado.
- ADR02: SQLite local em disco, nunca banco ativo em compartilhamento; integridade referencial habilitada; testar WAL, sincronização durável e bloqueio no Windows antes de fixar configuração.
- ADR03: ledger como fonte de verdade (`stock_movements` e `stock_movement_items`); saldo calculado em Python, sem materialização. Só reconsiderar mediante medição, decisão registrada e reconciliação transacional. A API não expõe edição/exclusão do histórico; triggers ainda pendentes.
- ADR04: dados e backups fora dos binários; migrações versionadas; backup antes de atualizar.
- ADR05: nenhum dado clínico; comunicação externa ausente.

Python, PySide6, SQLAlchemy e Alembic são escolhas propostas consolidadas no planejamento; versões, empacotamento, compatibilidade e licenças devem ser verificadas antes de instalar. Dependências auxiliares entram sob demanda. Não introduzir um framework de injeção de dependência ou microsserviços.

Referências técnicas para verificação posterior (não pesquisa executada nesta etapa): docs.python.org, doc.qt.io/qtforpython-6/, sqlite.org, docs.sqlalchemy.org, alembic.sqlalchemy.org.

## Decisões implementadas e limites
- ADR06: `BEGIN IMMEDIATE` em escritas de estoque; leituras usam `BEGIN`. Idempotência consultada dentro da transação. Sem WAL configurado.
- ADR07: data civil `America/Sao_Paulo`, timestamps UTC, tzdata declarado; validade inclusiva pendente de homologação.
- ADR08: snapshot imutável da requisição e agregação inteira em Python; limites de inteiro SQLite validados pelo serviço.
- ADR09: categorias/unidades textuais no cadastro; cinco tabelas existentes. Usuários, estados de estoque, auditoria, migrações, interface e recuperação ainda planejados. A camada application usa diretamente os modelos ORM e a engine; não alegar inversão de dependências completa nem introduzir repositórios genéricos para simular a arquitetura alvo.
