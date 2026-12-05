# FarmaCAPS — Credenciais locais (04B)

Escopo: primitiva de credenciais isolada, sem autenticação, sessões, persistência ou gestão de contas. Implementa parte da seção 4 de SECURITY_POLICY.md. Não autoriza uso operacional.

## Contrato

`farmacaps.infrastructure.passwords.PasswordCredentials` oferece `hash_password(password)` e `verify_password(password, encoded_hash)`. `validate_password` exige texto Unicode válido, 15–128 caracteres, até 512 bytes UTF-8, sem NUL. Espaços são preservados; não há normalização, truncamento ou regra de composição. A lista de senhas comuns/comprometidas continua pendente, inclusive bloqueio de senhas triviais compostas só por espaços. Não interpretar validação de formato como validação de força.

`hash_password` retorna uma string PHC gerada por argon2-cffi, Argon2id v19, memória 65536 KiB, 3 iterações, paralelismo 1, salt aleatório de 16 bytes e tag de 32 bytes. Erros de política ou hashing são `PasswordPolicyError`/`PasswordHashError`, com mensagens genéricas, sem interpolar credenciais. Não fornecer salt manualmente.

`verify_password` retorna `PasswordVerification(matches, needs_rehash)`. O valor booleano do resultado equivale a `matches`. Falha de formato, incompatibilidade, erro de verificação ou senha incorreta retornam `False, False`. `needs_rehash` só é calculado após verificação bem-sucedida. Não grava nada. Aceita exclusivamente o envelope PHC canônico Argon2id v19, memória 19456–65536 KiB, 2–3 iterações, paralelismo 1, salt de 16 bytes e tag de 16–32 bytes. Verifica comprimento e parâmetros antes da KDF, para limitar custo de hashes alterados. Perfis fora desse envelope (inclusive mais fortes) são recusados; futuras mudanças precisam de política explícita de compatibilidade. A biblioteca realiza a validação criptográfica; o filtro não substitui essa validação. O mínimo de senha também se aplica à verificação: não há senhas legadas autorizadas com comprimento inferior.

## Integração futura

- Serialização da KDF por lock compartilhado no processo limita operações simultâneas; não limita outros processos, fila de espera ou tentativas de login. Não executar KDF na thread gráfica nem dentro de transação SQLite longa. A limitação persistida, verificação comparável para usuário inexistente/inativo, mensagens genéricas de login e proteção contra enumeração ficam na 04D.
- Gestão de usuários deve aplicar política local de senhas comuns antes da criação/troca, evitar credenciais em logs, traces, snapshots e exports. Python não garante apagamento de strings da memória; não prometer zeroização.
- Rehash após verificação válida deve gerar novo hash e usar atualização condicional vinculada à revisão da credencial, revalidando estado da conta; nunca sobrescrever alteração concorrente. Não persistir senha ou token.
- Sem alterações no esquema, IDs provisórios, FC-011, sessões ou permissões nesta fase. A aplicação ainda não está autenticada.

## Verificação

Dependência nova: `argon2-cffi>=23.1,<26`; versão local 25.1.0. Testes unitários usam senhas sintéticas e exercitam parâmetros, salt, limites, Unicode, formato, falhas de backend, rehash e serialização. Benchmark local de cinco operações por tipo: mediana aproximada de 159 ms (hash) e 173 ms (verify). Não representa o hardware de destino; medir no Windows antes da distribuição. A reprodução exata das dependências permanece FC-006. Referência: https://argon2-cffi.readthedocs.io/en/stable/api.html
