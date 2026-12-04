[BUSINESS_RULES.md](https://github.com/user-attachments/files/35842360/BUSINESS_RULES.md)
# Regras de negócio — fonte de invariantes

| ID | Regra |
|---|---|
| RN01 | Produto é definido por apresentação/concentração/unidade, não só nome. Lote pertence a um produto e possui identificador próprio; não deduplicar só pelo nome ou validade. |
| RN02 | Quantidade base é inteira; o ledger registra delta assinado não nulo, positivo para entrada e negativo para saída; estorno inverte o delta. Cada produto tem uma unidade base imutável após movimentação, salvo migração autorizada com histórico. Conversões inteiras positivas e registradas no evento. |
| RN03 | Saldo por lote e estado nunca negativo. Saldo físico = soma dos estados físicos; saldo disponível exclui vencidos, quarentena e validade desconhecida quando obrigatória. Não contar frasco aberto como reserva. |
| RN04 | Para produto com validade obrigatória, lote sem data confirmada não pode ser consumido. Produto sem controle aplicável precisa de configuração aprovada, não inferida de célula vazia. |
| RN05 | Data de vencimento civil da unidade (`America/Sao_Paulo`): proposta de validade até o fim da data informada, vencido quando hoje > data efetiva; confirmar protocolo e casos de mês/ano com responsável. Não inventar dia de vencimento. |
| RN06 | Validade efetiva de embalagem aberta é o menor prazo aplicável entre validade original e após abertura segundo instruções aprovadas; prazo desconhecido quando exigido bloqueia disponibilidade. |
| RN07 | Sugestão PVPS (primeiro que vence, primeiro que sai) apenas entre lotes elegíveis. Ordenar por validade efetiva, recebimento e ID; data não aplicável por ordem de recebimento. Operador confirma lote físico; divergência da sugestão exige motivo. |
| RN08 | Eventos confirmados não são editados/apagados. Estorno integral único por operação, com motivo, referência e autor autorizado; se inversão causar saldo negativo, rejeitar e encaminhar a ajuste/inventário. Estorno de entrada não deve remover evento histórico. |
| RN09 | Entrada, saída, estorno, abertura, ajuste e auditoria correlata em uma transação. Chave de idempotência única por operação; repetição com conteúdo diferente rejeitada. |
| RN10 | Toda movimentação possui operador autenticado, data/hora, motivo categórico e linhas por lote/estado. Proibir dados de pacientes em campos livres; minimizar observações. |
| RN11 | Saídas de estoque controlado devem ser contabilizadas mesmo se também registradas no sistema online. Dispensação domiciliar agregada somente quando do mesmo estoque. Não duplicar registros individuais. |
| RN12 | Vencidos/quarentena não podem sair para consumo. Saídas por descarte/devolução devidamente autorizadas são permitidas e contabilizadas separadamente. Vencimento não é baixa automática. |
| RN13 | Abertura transfere unidade de reserva para em uso na mesma transação; baixa definitiva no consumo total/descarte/devolução. Rastrear cada embalagem aberta. Não estimar volume restante automaticamente. |
| RN14 | Inventário não sobrescreve saldo; gera diferenças justificadas aprovadas. Se saldo mudou desde a contagem, reconferir antes de confirmar. |
| RN15 | Alerta de validade com saldo físico positivo: limiares propostos 90/60/30/7 dias; vencido separado. Alertas de estoque baixo usam saldo disponível na unidade base, inclusive zero; sem limite configurado, indicar pendência, não inferir mínimo. |
| RN16 | Alertas são recalculados na abertura, após operações e em intervalo configurado (proposta 15 min enquanto aberto); leitura não resolve. Não prometer notificação com PC desligado. Reabertura de condição gera novo ciclo; deduplicar por chave de condição. |
| RN17 | Sugestão de reposição = max(0, estoque-alvo − saldo disponível − quantidade pendente de recebimento de pedidos encaminhados válidos). Não transformar sugestão em ordem automática; se estoque mínimo/ideal não definido, exigir avaliação. |
| RN18 | Solicitação: rascunho → encaminhada → parcial → integral; cancelamento com motivo para quantidade ainda pendente, preservando recebimentos. Não receber acima do pedido sem autorização e registro explícito como entrada adicional separada. |
| RN19 | Consumo médio considera apenas saídas por consumo/dispensação agregada, líquidas de estorno; não contabilizar descarte, transferência ou ajustes como consumo. Sem dados suficientes ou dias de falta, indicar limitação da estimativa. |
| RN20 | Nenhuma decisão terapêutica é automatizada. Remanejamento ou descarte segue aprovação e fluxo institucional. Controle especial continua sujeito aos registros oficiais. |

## Pendências para homologação
Unidade base por produto; manejo de materiais sem data de validade; prazo de uso após abertura; estoque domiciliar compartilhado ou separado; procedimentos de descarte e controlados; limiares por produto e tempo de reposição. Regras propostas não substituem protocolos da unidade.

## Estado no checkpoint 02C.4
As regras acima são requisitos do produto, não afirmações de implementação completa. O serviço atual valida saldo físico por lote, sinais, validade para consumo/descarte, estorno integral, atomicidade e idempotência. Estados físicos, FEFO, inventário, reposição, conversões nos lançamentos, autenticação, auditoria e imutabilidade cadastral continuam pendentes. RN02/RN08 exigem proteção adicional contra alterações do cadastro e histórico; FC-004 permanece aberto.
