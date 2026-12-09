export default function(pi: any) {
  pi.events.on('rpiv:ask-user:prompt', (payload: any) => {
    process.stderr.write('RPIV_FIXTURE '+JSON.stringify({toolCallId:payload.toolCallId})+'\n');
  });
}
