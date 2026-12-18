// Only live agent-loop turns inherit authority. Helpers, title generation and
// detached adapter calls get no interactive or write privileges.
export function bindPermissions(ctx, adapter, isAgentLoopRequest) {
  const owners = new Map();
  const safe = {mode:'read-only', approval:'never', preset:'isolated', roots:[]};
  function policy(o) {
    if (!o.sessionId || o.purpose || !isAgentLoopRequest(o)) return safe;
    const agent = ctx.agents.get(o.sessionId);
    const session = ctx.sessions.get(o.sessionId);
    if (!session || agent?.session !== session) return safe;
    const {mode,additionalWritableRoots} = ctx.sandboxPolicy.resolve({session});
    const approval = ctx.approval.overrideOf(session) ?? ctx.approval.config.policy ?? 'ask';
    const preset = ctx.permissionPresets.current(session);
    if (!['read-only','workspace-write','danger-full-access'].includes(mode) || !['ask','never'].includes(approval)) return safe;
    // Auto's native per-tool reviewer is not a blanket full-access grant.
    if (preset === 'auto') return {...safe, preset, mode:'workspace-write', approval};
    return {mode,approval,preset,roots:mode==='workspace-write' ? additionalWritableRoots || [] : []};
  }
  adapter.policy = policy;
  adapter.track = (o, stop) => {
    if (!o.sessionId || o.purpose) return;
    const set = owners.get(o.sessionId) || new Set();
    set.add(stop); owners.set(o.sessionId,set);
    return () => { set.delete(stop); if (!set.size) owners.delete(o.sessionId); };
  };
  ctx.on('session/event',(session,event)=>{
    if (['sandbox/mode','approval/policy','permission/preset','working-directory/change'].includes(event.type)) {
      for (const stop of owners.get(session.id) || []) stop();
    }
  });
  adapter.approve = async (o, initial, event, callId, signal) => {
    const current = () => JSON.stringify(policy(o)) === JSON.stringify(initial);
    if (initial.approval !== 'ask' || !current() || signal.aborted) return false;
    const agent = ctx.agents.get(o.sessionId);
    if (!agent || agent.session !== ctx.sessions.get(o.sessionId)) return false;
    const result = await ctx.approval.request({agent, signal, toolName:event.tool,
      ...(callId ? {callId} : {}), reason:event.reason.split("\n",1)[0],
      displayReason:{zh:event.reason,en:event.reason}});
    return result === 'allowed-once' && !signal.aborted && current() && ctx.agents.get(o.sessionId) === agent;
  };
}
