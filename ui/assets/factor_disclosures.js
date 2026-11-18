export default function render({data,setStateValue}) {
  const state={...data.opened};
  function toggle(event) {
    const details=event.target, card=details.closest?.('article.factor-card');
    if (!card || details.tagName!=='DETAILS') return;
    const factor=card.dataset.factor;
    if (Boolean(state[factor])===details.open) return;
    state[factor]=details.open;
    setStateValue('change',{factor,open:details.open});
  }
  document.addEventListener('toggle',toggle,true);
  return ()=>document.removeEventListener('toggle',toggle,true);
}
