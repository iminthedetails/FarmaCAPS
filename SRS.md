# SRS — Especificação funcional e não funcional

## Requisitos funcionais (MVP)
| ID | Requisito | Critério observável |
|---|---|---|
| RF01 | Login e sessão individual | Usuário ativo entra; credencial inválida não concede acesso |
| RF02 | Cadastro de produtos, categorias e unidades | Busca por nome; concentração/apresentação quando aplicável; inativar sem perder histórico |
| RF03 | Registrar entrada | Produto, lote real, validade ou situação justificada, quantidade, origem e operador; saldo atualizado atomicamente |
| RF04 | Registrar saída rápida | Produto, motivo, quantidade, lote físico confirmado, operador; impedir saída inválida |
| RF05 | Controlar validade e estados físicos | Lotes disponíveis, abertos, em quarentena; vencidos identificados e bloqueados para consumo |
| RF06 | Estorno | Evento inverso referenciado; motivo obrigatório; somente perfil autorizado |
| RF07 | Inventário | Contagem por lote/estado; divergência revisada e ajustada por enfermeira |
| RF08 | Alertas | Vencido, próximo vencimento, estoque baixo, sem saldo, dados faltantes, reposição pendente/atrasada e backup atrasado |
| RF09 | Reposição | Lista sugerida, revisão manual, encaminhamento registrado, recebimento parcial/integral, cancelamento |
| RF10 | Relatórios | Período e filtros; consumo, perdas, inventário, validade e abastecimento; exportação XLSX sem dados clínicos |
| RF11 | Importação | Prévia, mapeamento, erros por linha, confirmação e abertura de inventário auditável |
| RF12 | Auditoria | Histórico de operações, mudanças de parâmetros e segurança; sem edição pela UI |
| RF13 | Backup e recuperação | Cópia consistente, verificação, restauração autorizada, log e teste |
| RF14 | Controle de abertura | Transferência reserva→em uso, identificação da embalagem e prazo quando aplicável |
| RF15 | Configurações | Limiares, locais, unidades, contas e parâmetros conforme perfil |

## Fluxos essenciais
**Entrada:** selecionar produto, preencher lote/validade, unidade recebida e fator de conversão; apresentar quantidade base; confirmar; exibir recibo interno. Lotes desconhecidos ficam em pendência/quarentena, não disponíveis.

**Saída:** pesquisar produto, informar quantidade/motivo, sugerir lotes PVPS, conferir lote efetivamente retirado, confirmar. Permitir vários lotes em uma operação. Vencidos só podem sair por descarte/devolução ou outro destino formal autorizado que não seja consumo. Sem campo de paciente.

**Inventário:** iniciar sessão de contagem, registrar saldo esperado e físico, revisar diferença e versão do estoque; se houver movimentação desde contagem, exigir reconferência; confirmar ajustes atômicos. Contagem não altera saldo até aprovação.

**Reposição:** selecionar sugestões, informar quantidades finais e registrar envio já feito pela coordenadora; receber itens por lote, vincular entrada à solicitação quando houver; atualizar situação sem substituir o formulário oficial.

**Embalagem aberta:** selecionar unidade lacrada, confirmar abertura, registrar data e prazo definido por regra autorizada; consumir/descartar embalagem com baixa física. Não estimar doses restantes. Exibir separadamente reserva e em uso.

## Requisitos não funcionais
- RNF01: operar integralmente offline, sem escuta de rede e sem envio de telemetria.
- RNF02: português brasileiro, teclado/mouse, resolução mínima proposta 1366×768, suporte a escala do Windows; não depender de cor para comunicar alertas.
- RNF03: alvo de teste inicial 500 produtos, 5.000 lotes e 100.000 eventos sintéticos; operações comuns até 2 s e inicialização até 10 s no computador alvo (medir; ajustar após homologação). Operações demoradas com progresso e sem travar UI.
- RNF04: impedir saldo negativo, duplicação e commit parcial; preservar histórico após falhas.
- RNF05: proteção de credenciais, sessões e permissões em casos de uso, não só na UI.
- RNF06: banco em pasta de dados local separada de binários; instalação/atualização preserva dados.
- RNF07: backups com RPO proposto de 24 h e RTO proposto de 4 h, condicionados a mídia disponível, computador funcional/substituto e teste.
- RNF08: mensagens claras; log sem segredos ou dados de pacientes; sem campos clínicos.
- RNF09: instalação e restauração testadas em Windows compatível e homologado, sob conta não administrativa para operação.
