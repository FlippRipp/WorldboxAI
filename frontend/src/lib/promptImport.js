export function appendImportedBlocks(existing, imported) {
  const usedIds = new Set(existing.map((block) => block.id));
  // Leave IDs belonging to other incoming blocks available to those blocks.
  const reservedIds = new Set([...usedIds, ...imported.map((block) => block.id)]);
  const additions = imported.map((block) => {
    const baseId = block.id;
    let id = baseId;
    let suffix = 2;
    if (usedIds.has(id)) {
      do {
        id = `${baseId}_${suffix++}`;
      } while (reservedIds.has(id));
    }
    usedIds.add(id);
    reservedIds.add(id);
    return { ...block, id };
  });

  const chatHistoryIndex = existing.findIndex((block) => block.type === 'chat_history');
  if (chatHistoryIndex === -1) {
    return [...existing, ...additions];
  }

  // Place imported system_relative blocks before chat_history so they stay in
  // the prompt prefix (preserving prompt caching and proper role ordering),
  // while keeping chat_injection blocks after chat_history so ST macro
  // variables defined in system blocks are already set when injections run.
  const preHistory = [];
  const postHistory = [];
  for (const block of additions) {
    if (block.placement === 'chat_injection') {
      postHistory.push(block);
    } else {
      preHistory.push(block);
    }
  }
  return [
    ...existing.slice(0, chatHistoryIndex),
    ...preHistory,
    ...existing.slice(chatHistoryIndex),
    ...postHistory,
  ];
}
