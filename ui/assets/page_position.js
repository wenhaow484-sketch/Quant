export default function render({data}) {
  const main = document.querySelector('[data-testid="stMain"]');
  if (!main) return;
  const previous = main.dataset.quantLocation;
  main.dataset.quantLocation = data.location;
  if (!previous || previous === data.location) return;
  // A new study or account opens at its heading. Filters and chart updates keep the reading position.
  const frame = requestAnimationFrame(() => main.scrollTo({top: 0, behavior: 'instant'}));
  return () => cancelAnimationFrame(frame);
}
