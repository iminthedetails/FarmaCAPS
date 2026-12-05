# Fundação das contas e provisionamento inicial (04C.1)

Implementação parcial da seção 5 de SECURITY_POLICY.md. Não é autenticação, autorização ou gestão administrativa completa. O fluxo interativo local de instalação ainda não existe e não se deve chamar `provision` a partir de UI não confiável. Não há senha padrão, CLI com senha em argumentos, provisionamento automático ou mecanismo de recuperação.

## Banco

Revisão `0003_account_foundation`, filha de `0002_history_guards`, sem rebuild de tabelas existentes. Adiciona `user_security_state` (FK RESTRICT, revisão de credencial, indicador de troca obrigatória) e `security_events` (FK RESTRICT, evento ADMIN_BOOTSTRAPPED/SUCCESS com ator nulo e alvo real, timestamp UTC). A auditoria de segurança ainda não aceita outros tipos de evento: será estendida por revisão própria. Não atribui identidades a operadores legados. A migração recusa qualquer conta antiga, inclusive inativa, sem modificar dados. Históricos operacionais sem contas são preservados pela migração, mas não são elegíveis ao provisionamento. Não apagar registros para contornar essa recusa; definir migração institucional separada.

Nove triggers adicionais protegem a identidade de usuários e estado de credencial contra exclusão/substituição e mudança de identidade, e tornam eventos de segurança append-only. As 53 triggers anteriores são preservadas byte a byte (definição SQL refletida). Essas barreiras não são autorização: acesso SQL arbitrário continua fora da fronteira de confiança. Ainda não impedem toda mudança de perfil/senha ou desativação do último administrador; tais operações não têm API implementada.

## Contrato interno

`AccountBootstrap(engine).provision(username, display_name, password)` é reservado à futura rotina de instalação local explícita e autorizada. Valida identidade e senha; gera hash fora do bloqueio de escrita; em BEGIN IMMEDIATE confere a revisão exata e a ausência de registros nas 17 tabelas de aplicação (a partir de 0005_account_administration); cria exclusivamente TECHNICAL_ADMIN ativo, estado de credencial inicial e evento de sucesso na mesma transação. Uma segunda chamada é recusada, inclusive em concorrência. Não recebe perfil nem actor_id arbitrário. Retorna snapshot sem senha ou hash. A ausência de ator autenticado no bootstrap é explícita, sem identidade fictícia. O relógio é normalizado em UTC consciente para a criação e o evento; SQLite armazena UTC sem offset. Leitura genérica de timestamps legados e FC-011 permanecem pendentes. Não habilitar log de parâmetros SQL nem logs de variáveis locais com credenciais.

## Validação e próximos passos

Testes de migração inicial comparam apenas as tabelas existentes na revisão 0001; a paridade integral é verificada no head. Os testes de migração preservam o teste de rollback e verificam que as definições das 53 triggers não mudaram. Testes específicos cobrem concorrência, recusa de banco não vazio/versão anterior, rollback da conta e auditoria, credenciais reais e bloqueio de alteração de identidade. Downgrade recusado.

A próxima entrega deverá implementar autenticação e contexto de sessão confiável antes das operações administrativas de criação, alteração de perfil, desativação e reset. Posteriormente, implementar proteção do último administrador/coordenador, revisão e revogação atômicas, auditoria expandida e vínculo referencial dos atores operacionais. Não usar em produção. O procedimento institucional interativo, recuperação e proteção contra senhas comuns ainda precisam ser definidos.

Atualização 04C.2: a administração autenticada de contas está implementada em `ACCOUNT_ADMINISTRATION.md`. As limitações anteriores descrevem a entrega inicial; ainda não existe fluxo de instalação interativo nem recuperação institucional.
