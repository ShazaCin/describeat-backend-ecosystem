# Match MCP server

An [MCP](https://modelcontextprotocol.io) server that exposes the
DescribeAT catalogue and matcher to other agents, so that a client does
not have to reimplement access to either.

It wraps the same matcher the HTTP service uses — see
[`../match-service`](../match-service) — so an agent and the app get
the same answer to the same question.

## Why the tools are coarse

The tools are deliberately few and stable:

| Tool | Answers |
| --- | --- |
| `search_catalogue` | What titles are there? |
| `match_audio` | What is playing in this recording, and where in it? |
| `catalogue_status` | Can this service's answers be trusted? |

The point of an MCP server is that the thing underneath can change — a
different model, a different index, a different algorithm — without
breaking the clients that call it. Three tools with stable names do
that. Thirty tools that mirror the matcher's internals would mean every
change to the matcher is a breaking change for every client.

So the names and the result shapes are the contract. The
implementation behind them is not.

## What it deliberately does not do

**There is no tool for describing what happens at a moment in a title.**

It was planned, and building it found that it cannot be answered from
what this service holds. An audio description track in DescribeAT is a
whole narrated audio file, and the descriptions are spoken inside it —
[`AdTrack`](https://github.com/ShazaCin/describeat-app-public/blob/main/types.ts)
carries a narrator, a language and a URL, and no timing at all. Nothing
in the catalogue says where any one description starts.

A tool that returned an empty list would be worse than no tool, because
a client would read the emptiness as *this title has no description
here* rather than *this service does not know*. The absence is the
honest answer.

What is needed to build it is a description timeline: the start and end
of each description, per title. That is a data question, not a
matching one, and it belongs with whoever owns the catalogue.

## Running it

The server needs the same environment variables as the HTTP service, so
one deployment's configuration works for both:

| Variable | Needed | What it is |
| --- | --- | --- |
| `DESCRIBEAT_MATCH_MODEL` | yes | The trained checkpoint |
| `DESCRIBEAT_MATCH_INDEX` | yes | The catalogue index to search |
| `DESCRIBEAT_MATCH_CATALOGUE` | no | The title-id catalogue file |
| `DESCRIBEAT_MATCH_DEVICE` | no | `cpu` or `cuda`; guessed when unset |
| `DESCRIBEAT_MATCH_CONFIDENCE` | no | The cut-off for a confident match; 0.85 |

### Over stdio, for a local agent

```bash
describeat-match-mcp
```

A local agent launches the command as a child process and speaks to it
over stdin and stdout. Anything the server has to say about itself goes
to **stderr**, because on stdio the protocol owns stdout and a stray
print corrupts the stream.

A client that takes a JSON configuration:

```json
{
  "mcpServers": {
    "describeat": {
      "command": "describeat-match-mcp",
      "env": {
        "DESCRIBEAT_MATCH_MODEL": "/data/model.pt",
        "DESCRIBEAT_MATCH_INDEX": "/data/index.pt",
        "DESCRIBEAT_MATCH_CATALOGUE": "/data/catalogue.json"
      }
    }
  }
}
```

### Over HTTP, for a hosted deployment

```bash
describeat-match-mcp --transport streamable-http --port 8000
```

The endpoint is `/mcp`. Add `--stateless` behind a load balancer, where
a client's next request may reach a different instance and a session
held in one instance's memory would be lost.

The server listens on every interface by default, because it is meant
to run in a container and a container that listens only on its own
loopback address cannot be reached from outside it. Pass `--host
127.0.0.1` to keep it to the machine it runs on.

## What the tools answer

### `match_audio`

```json
{
  "status": "SUCCESS",
  "match": {
    "title_id": "2b237778-…",
    "song_id": 11,
    "name": "The Kitchen",
    "key": "kitchen-001",
    "offset_seconds": 3227.73,
    "confidence": 0.94
  },
  "confidence_check_value": 0.85
}
```

`offset_seconds` is the position in the title's timeline at the moment
the recording *starts* — the same meaning the app gives it, where it
adds the time elapsed since recording began and seeks there.

**A match below the cut-off comes back as `closest_matches` rather than
`match`.** That is deliberate: the honest thing to do with an unsure
match is to offer the listener the choice, and a client that presented
a suggestion as a certainty would be acting on a number the matcher
does not stand behind.

A recording that cannot be read answers `FAILED` with the reason. That
is a problem with that recording, not with the catalogue, and saying so
stops a client concluding the service is broken.

### `search_catalogue`

```json
{
  "status": "SUCCESS",
  "titles": [{ "title_id": "2b237778-…", "song_id": 11, "name": "The Kitchen", "key": "kitchen-001" }],
  "returned": 1,
  "total_in_catalogue": 173
}
```

A plain case-insensitive substring over the name, because the catalogue
is a few hundred titles and a fuzzy index would be more machinery than
the question deserves. A search that finds nothing is an empty list
with `SUCCESS`, not a failure — an empty result is an answer.

The catalogue is refreshed before it is read, so a title added by the
[fingerprinter](../match-fingerprint) is findable without a restart.

### `catalogue_status`

The matcher's own health check, which reads what is already in memory
rather than loading anything: how many titles and patches it holds, the
cut-off it applies, and any problems. A probe that loaded the model
would cost a GPU second every few seconds.

## Development

```bash
python -m pip install -e "../match-train[dev]"
python -m pip install -e "../match-service[dev]"
python -m pip install -e ".[dev]"

python -m pytest tests/ -v
```

The tests go through a real `mcp.Client` against the real server,
rather than calling the tool functions directly. What they check is the
contract a client sees — the tool names, the argument schemas and the
result shapes. A test that called the function underneath would pass
while a client could not call it at all.

The matcher underneath is a stand-in, because these tests are about the
protocol rather than about matching. The matcher is tested in
[`../match-service`](../match-service).
