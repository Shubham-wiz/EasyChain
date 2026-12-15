export function run(data, settings) {
  // Trim the text to the first words and change its case.
  const words = String(data[settings.source] ?? "").split(/\s+/).filter(Boolean);
  let text = words.slice(0, Number(settings.max_words)).join(" ");
  if (settings.mode === "upper") {
    text = text.toUpperCase();
  } else if (settings.mode === "title") {
    text = text.toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
  } else {
    text = text.toLowerCase();
  }
  return { [settings.save_as]: settings.prefix + text };
}
