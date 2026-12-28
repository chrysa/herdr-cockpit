# herdr: requests to upstream

Gaps found while building the cockpit. The cockpit works around each one; none is fixed here.

1. **Agent list grouped by tab or pane.** `ui.agent_panel_sort` offers only `priority` and `spaces`.
   Panes of one split interleave under `priority`. Workaround: `spaces`, which loses the attention order.
2. **Native separator between panes in the agent list.** Today agent-info publishes a `sep` token
   under each agent that shares its tab. A native divider would drop the token.
3. **Row limit per agent.** herdr allows 16 metadata rows per agent. Subtasks are capped at 12
   to leave room for the line, the last tool call, the separator and "+N".
4. **Plan windows per account.** Claude does not report `five_hour` for every account (seen on a Max
   account outside an organization). The tab bar shows `5h –` in that case.
5. **Reload of plugin code.** `herdr server reload-config` reloads herdr's config, not plugin code.
   agent-info restarts its own daemon when its Python files change.
