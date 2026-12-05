# Gragas Assist

Assistente local de League of Legends com interface web simples. Não requer Flask,
Node, pip, chave da API pública da Riot nem instalação de dependências.

## Como executar

1. Execute **`start.bat`** com um duplo clique. Requer Python 3.10+.
2. A página `http://127.0.0.1:8765` abrirá no navegador padrão.
3. Escolha até três campeões para pick e três para ban, na ordem desejada.
4. Ative as automações que quiser usar. Abra o cliente do LoL se ainda estiver fechado.

As três automações começam **desligadas na primeira execução**. Alterações são
salvas automaticamente em `data/settings.json` e restauradas ao reiniciar.
O assistente detecta e reconecta ao cliente automaticamente.

Para encerrar, clique em **Encerrar aplicativo** ou feche o terminal / pressione
Ctrl+C nele. Fechar somente a página do navegador não para o servidor local.

Também é possível executar `python app.py` ou `start.bat --no-browser`.
Se a porta estiver ocupada, use `start.bat --port 8766`.
O iniciador localiza instalações do Python do Windows, inclusive o gerenciador de
instalação usado pelo Python 3.14. Caso necessário, defina a variável de ambiente
`GRAGAS_PYTHON` com o caminho completo do interpretador.

## Comportamento

- **Aceite:** observa o ready check e aceita apenas quando está em andamento
  e o jogador ainda não respondeu. Evita enviar novamente um aceite bem-sucedido.
- **Pick:** na fase de declaração, mostra o campeão da primeira posição sem
  confirmar o pick. Quando chega o turno do jogador, tenta a primeira preferência
  permitida pelo cliente, respeitando bans e picks já realizados.
- **Ban:** no turno do jogador, usa a primeira preferência permitida pelo cliente.
  Ignora campeões já banidos/selecionados, intenções de aliados e, se o auto-pick
  estiver ligado, os próprios campeões escolhidos para pick.
- Se nenhuma das três preferências estiver disponível, não escolhe um campeão
  aleatório. O jogador deverá escolher manualmente.
- Antes de cada aceite, pré-pick, pick, ban e nova tentativa, sorteia uma espera
  entre 3 e 5 segundos. O monitoramento continua durante a espera; se a ação
  não for mais válida ou a automação for desligada, a execução é cancelada.
  Com um turno mais curto que a espera, pode ser necessário agir manualmente.
- A automação não entra em filas, não cria lobbies e não faz ações durante a partida.
  Picks/bans funcionam nos modos que oferecem as ações normais de champion select
  no cliente. Modos sem esse fluxo (ex.: seleção aleatória) não são automatizados.

O catálogo inicial dos campeões do modo padrão vem de um snapshot consultado
em 05/12/2026 no [CommunityDragon](https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/pt_br/v1/champion-summary.json),
com 173 nomes e IDs. O programa tenta buscar a versão mais recente do
[Data Dragon oficial](https://developer.riotgames.com/docs/lol#data-dragon) ao
iniciar e quando você clica em Atualizar lista. A última lista válida é mantida
em cache; se a internet estiver indisponível, usa o cache ou o snapshot incluído.

As seis preferências exibem retratos quadrados dos campeões escolhidos. Os
retratos são obtidos sob demanda no Data Dragon, com fallback pelo CommunityDragon,
e ficam em `data/champion-icons/` para reutilização offline. A seleção continua
por nome; quando uma imagem não estiver disponível, as iniciais são exibidas.

## Organização

| Arquivo | Responsabilidade |
|---|---|
| `start.bat` | Localiza o Python e inicia tudo. |
| `app.py` | Servidor local, estado, catálogo, configuração e loop de conexão. |
| `lcu.py` | Descoberta de credenciais e cliente HTTPS local. |
| `automation.py` | Regras de aceite, hover, pick e ban. |
| `portraits.py` | Consulta e cache local dos retratos de campeão. |
| `index.html` | Interface web, CSS e JavaScript, sem bibliotecas externas. |
| `champions.json` | Catálogo inicial para uso offline. |
| `tests/` | Testes de integração simulados e regras de automação. |
| `old_auto_accept.py` | Script original preservado, não utilizado pelo app. |

O servidor escuta somente em `127.0.0.1`. As operações que alteram configurações
exigem um token local da interface, e credenciais da LCU nunca são enviadas à
página ou armazenadas em disco. Como a LCU usa um certificado próprio, a
exceção de TLS é restrita à conexão local. É possível usar um certificado CA
da Riot definindo `LCU_CA_FILE` com o caminho do PEM.

## Testes

```powershell
python -m unittest discover -s tests -v
```

Os testes de automação utilizam uma API simulada, não entram em partidas reais.
O acesso ao cliente real depende do ambiente e da versão atual do jogo.

Documentação da integração: [LCU API](https://lcu.kebs.dev/),
[Riot Developer Portal](https://developer.riotgames.com/docs/lol).

## Aviso

A LCU não possui suporte oficial para aplicativos de terceiros e pode mudar
sem aviso. Consulte a [política de aplicativos de terceiros da Riot](https://support.riotgames.com/en-us/riot/events/third-party-applications).
Automatizar ações em nome do jogador pode violar as regras; use a seu critério.
Gragas Assist não é endossado pela Riot Games e não representa a Riot Games.
