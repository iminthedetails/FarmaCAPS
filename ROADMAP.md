[ROADMAP.md](https://github.com/user-attachments/files/35842375/ROADMAP.md)
# Roadmap — informativo, sem autorização automática

| Fase | Entrega | Estado |
|---|---|---|
| 00 | Engenharia de requisitos | Documentada; homologação pendente |
| 01 | Fundação Python | Concluída |
| 02A | Infraestrutura SQLite | Concluída |
| 02B | Produtos, lotes e conversões | Concluída |
| 02C.1 | Modelos do ledger | Concluída |
| 02C.2 | Serviço transacional | Concluída |
| 02C.3 | Auditoria independente | Executada; achados registrados |
| 02C.4 | Correções FC-001 a FC-003 | Implementadas |
| 02C.5 | Auditoria diferencial | PASS WITH CONDITIONS (114 testes) |
| 02C.6 | Sincronização GitHub e documentação | Código atualizado segundo usuário; revisão documental preparada, publicação a confirmar |
| 02D | Entidades auxiliares e proteção cadastral | Pendente; detalhar em tarefas pequenas |
| 02E | Migrações Alembic | Pendente |
| 02F | Auditoria da persistência | Pendente |
| 03 | Demais regras de negócio | Pendente |
| 04 | Autenticação e auditoria | Pendente |
| 05 | Interface desktop | Pendente |
| 06 | Alertas, reposição e relatórios | Pendente |
| 07 | Importação, backups e recuperação | Pendente |
| 08 | Distribuição e auditoria | Pendente |
| 09 | Homologação institucional | Pendente |

FC-004: imutabilidade da unidade base e vínculo lote/produto — aberto; tratar na gestão cadastral e persistência. FC-005: divergências documentais — atualização preparada nesta revisão, confirmar commit. FC-006: dependências reproduzíveis — aberto, resolver antes do empacotamento.

Modelos: Hydrogen para tarefas simples; Neon para implementação complexa; revisão independente pontual. Orchestrator desativado por padrão. O roadmap não autoriza tarefas futuras. Commit/push apenas com autorização. Não presumir que uma nova conversa remota tem o mesmo workspace ou acesso Git.

Pendências antes de produção: Windows, permissões, controlados, unidades, abertura, estoque domiciliar separado ou compartilhado, níveis de reposição, destino de backup, migrações, proteção de histórico, autorização institucional e homologação.
