# FarmaCAPS — Fundação de autorização operacional (04E.1)

Referência informada: `ae404da`, 538 testes, revisão `0005_account_administration`.
Estado: infraestrutura interna implementada; **os serviços operacionais anteriores ainda não
estão protegidos**. Não expor o núcleo anterior à interface gráfica ou a usuários até a
integração completa, migração dos atores e auditoria 04G.

## Escopo e fronteira de confiança

A matriz de `SECURITY_POLICY.md`, seções 2, 3 e 7, é traduzida em 24 permissões
operacionais explícitas. C = NURSING_COORDINATOR, T = NURSING_TECHNICIAN,
L = READ_ONLY, A = TECHNICAL_ADMIN. A não herda permissões operacionais. Nenhum
papel desconhecido, valor de enum textual fornecido por um chamador ou nova ação
não cadastrada recebe autorização. A política de administração de contas existente
continua independente e não foi alterada. Permissões futuras de backup, exportação,
auditoria e abertura inicial ainda não estão expostas nesta matriz.

| Permissões | Perfis |
|---|---|
| READ_CATALOG, READ_STOCK, READ_INVENTORY, READ_REPLENISHMENT, READ_INDICATORS | C/T/L |
| CREATE_LOT, STOCK_RECEIPT, STOCK_CONSUMPTION, STOCK_DISPENSING | C/T |
| OPEN_INVENTORY, RECORD_COUNT, RECEIVE_REPLENISHMENT | C/T |
| WRITE_CATALOG, STOCK_TRANSFER, STOCK_RETURN, STOCK_LOSS, STOCK_DAMAGE, STOCK_EXPIRY_DISPOSAL | C |
| STOCK_REVERSE, APPROVE_INVENTORY, CANCEL_INVENTORY | C |
| CREATE_REPLENISHMENT, FORWARD_REPLENISHMENT, CANCEL_REPLENISHMENT | C |

`_direct_movement_permission` mapeia os 14 tipos do modelo: 10 tipos ordinários
permitidos conforme perfil e 4 tipos recusados (INITIAL_INVENTORY, ADJUSTMENT_IN,
ADJUSTMENT_OUT, REVERSAL). Estorno usa permissão específica STOCK_REVERSE;
ajustes de inventário deverão originar-se da aprovação autorizada. Recebimentos
vinculados a pedido deverão continuar no serviço de reposições. A distinção da
origem e o fluxo inicial serão implementados na integração dos respectivos serviços;
o mapeamento não substitui validações de negócio.

## Contextos internos

`OperationalAuthorization` recebe a instância confiável de `SessionManager`.
`_read(token, permission)` aceita exclusivamente permissão de leitura e entrega
uma Session interna: identidade e dados devem ser consultados na mesma transação.
O contexto não renova inatividade; revalida a expiração antes de concluir e fecha
sem commit. O snapshot do banco é a referência da leitura. Não gravar, fazer
commit, usar objetos ORM fora do contexto ou retornar Session para a UI.

`_write(token, permission)` aceita somente permissões de escrita. Reutiliza
`SessionManager._authorized_write`, que mantém o lock de sessão e adquire o
BEGIN IMMEDIATE antes de revalidar conta, revisão e papel. A permissão é verificada
antes de entregar a Session e a identidade verificada. O ator deverá ser derivado
de `identity.user_id` pelo futuro caso de uso, nunca de um valor vindo da UI.
Estorno e aprovação de inventário exigem autenticação recente (menos de cinco
minutos); demais ações operacionais exigem sessão normal válida. A expiração é
reverificada antes da conclusão. Falhas no corpo da operação provocam rollback.

O lock de sessão serializa logout/bloqueio concorrente com o contexto, dentro da
mesma instância. Operações iniciadas antes de logout podem concluir antes que o
logout adquira o lock. Alterações da conta por outra conexão são observadas na
próxima validação; o BEGIN IMMEDIATE impede mudança concorrente durante escrita.
Leituras utilizam o snapshot correspondente; não alegar revogação instantânea de
um resultado já autorizado. Não chamar login/logout/lock, KDF ou operações de banco
aninhadas dentro de um contexto. A UI não escolhe permissões, recebe Session nem
fornece `SessionIdentity`; não há executor genérico público. O processo Python
não constitui sandbox. A garantia depende da integração correta dos casos de uso.

## Próximos incrementos

1. Integrar consultas/catálogo, sem segunda transação.
2. Integrar estoque, incluindo tipos, ator autenticado, replay e estorno.
3. Integrar inventário e reposições, propagando identidade aos fluxos internos.
4. Migrar FKs de atores com preservação das 68 triggers, recusa de órfãos e rollback.
5. Auditar cobertura de entradas públicas e eventos de segurança e operação.

Nenhuma revisão, tabela, dependência, serviço operacional ou teste anterior alterado
nesta subfase. Ainda não há proteção contra chamadas diretas aos serviços legados.
Os papéis e a exigência de autenticação recente continuam sujeitos à homologação.
