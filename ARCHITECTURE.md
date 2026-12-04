# Arquitetura — proposta
Monólito modular Python desktop. Fluxo Qt Widgets → casos de uso → domínio e portas → adaptadores SQLite/SQLAlchemy. Sem servidor ou rede. Dependências apontam para o domínio; evitar abstrações sem caso de uso. Transações gerenciadas pela aplicação; projeções e auditoria escritas junto às operações. Interface não manipula saldo.

## Decisões iniciais (ADRs resumidas)
- ADR01: desktop offline em um PC; reconsiderar só se uso multiestação for autorizado.
- ADR02: SQLite local em disco, nunca banco ativo em compartilhamento; integridade referencial habilitada; testar WAL, sincronização durável e bloqueio no Windows antes de fixar configuração.
- ADR03: ledger imutável pela aplicação, saldo materializado opcional apenas se atômico e reconciliável.
- ADR04: dados e backups fora dos binários; migrações versionadas; backup antes de atualizar.
- ADR05: nenhum dado clínico; comunicação externa ausente.

Python, PySide6, SQLAlchemy e Alembic são escolhas propostas consolidadas no planejamento; versões, empacotamento, compatibilidade e licenças devem ser verificadas antes de instalar. Dependências auxiliares entram sob demanda. Não introduzir um framework de injeção de dependência ou microsserviços.

Referências técnicas para verificação posterior (não pesquisa executada nesta etapa): docs.python.org, doc.qt.io/qtforpython-6/, sqlite.org, docs.sqlalchemy.org, alembic.sqlalchemy.org.
