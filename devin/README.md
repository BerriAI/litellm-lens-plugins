# LiteLLM Lens for Devin

A Devin plugin that sends each Devin session to LiteLLM Lens: every prompt, the replies Devin sent, and every tool call with its input and output. It works in Devin cloud sessions, the Devin CLI and Devin Desktop, and it uses the hooks Devin already fires, so nothing has to change in how Devin runs

## Install

Add the plugin to your Devin plugins manifest (Settings, Plugins, for yourself or the whole organization):

```json
{
  "plugins": {
    "litellm-lens": {
      "source": "git-subdir",
      "url": "https://github.com/BerriAI/litellm-lens-plugins.git",
      "path": "devin"
    }
  }
}
```

For the CLI, run `devin plugins install BerriAI/litellm-lens-plugins#devin`

Then save two secrets in Devin so every session gets them as environment variables: `LENS_URL`, your Lens or LiteLLM gateway address, and `LENS_TRACING_KEY`, a Lens tracing key (or a LiteLLM key when sending through the gateway). The plugin stays off while either is missing. `LENS_HEADERS` optionally adds request headers as `name=value` pairs separated by commas, the format of `OTEL_EXPORTER_OTLP_HEADERS`. Python 3.10 or later must be on the path, and the plugin uses the standard library only

## What is sent

One session is one trace. Each user prompt is an agent step whose input is the prompt and whose output is what Devin sent back with `message_user`, and each tool call is a child step with its arguments, its result, and an error status when the tool failed or never finished. The trace carries the Devin session id, a link back to the session, the prompt id and the working directory. Slack and chat wrappers around a prompt are removed so the step shows the message itself

Devin's hooks do not expose model calls, token counts or ACU usage, so those are not in the trace. A single field is capped at 128 KiB with the middle removed, and one request at 512 KiB. The tracing key, extra header values, and the value of any environment variable whose name looks like a secret (for example `*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`) are replaced with `[redacted]` before anything leaves the machine. Other secrets that appear in tool output are sent as is

## How it works

Every hook appends its event to a per-session log in the plugin's data directory (`PLUGIN_DATA`, or `~/.devin/lens`) and returns at once. `Stop`, `SessionEnd` and each new prompt start a detached process that groups the log into turns and posts the finished ones as OTLP/JSON to `/v1/traces`, so Devin never waits on the network. A turn is finished when Devin stops or the next prompt arrives. Sent span ids are remembered only after Lens accepts them, so a failed send is retried on the next turn end, a turn is never sent twice, and a tool call that completes after its turn was sent is still added to that turn. The last failure is written to `last_error.txt`

## Tests

```bash
python3 -m unittest discover -s tests
```
