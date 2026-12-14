// The user's own order for the left-menu items inside each module (Taskosphere, Finix, ...).
// Saved in this browser, per user. Items the user never placed (for example a page added
// later) keep their standard position after the placed ones.
import { useCallback, useEffect, useState } from "react";

const keyFor = (userId) => `tasko_sidebar_order_${userId || "anon"}`;

function readLocal(userId) {
  try {
    const raw = JSON.parse(localStorage.getItem(keyFor(userId)) || "null");
    return raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  } catch {
    return {};
  }
}

function writeLocal(userId, order) {
  try { localStorage.setItem(keyFor(userId), JSON.stringify(order)); } catch { /* storage full or blocked */ }
}

/** Order `ids` by the saved order; ids the user never placed keep their default order at the end. */
export function applyTabOrder(ids, order = []) {
  const unique = [...new Set(ids)];
  const placed = order.filter((id) => unique.includes(id));
  return [...placed, ...unique.filter((id) => !placed.includes(id))];
}

/** Move `id` to sit before `beforeId` (or to the end when beforeId is null) within `ids`. */
export function moveTab(ids, id, beforeId) {
  if (id === beforeId) return ids;
  const rest = ids.filter((x) => x !== id);
  const at = beforeId == null ? rest.length : rest.indexOf(beforeId);
  rest.splice(at < 0 ? rest.length : at, 0, id);
  return rest;
}

export function useSidebarOrder(userId) {
  const [order, setOrder] = useState(() => readLocal(userId));
  useEffect(() => { setOrder(readLocal(userId)); }, [userId]);

  const persist = useCallback((next) => { setOrder(next); writeLocal(userId, next); }, [userId]);

  return {
    order,
    setGroupOrder: (groupId, paths) => persist({ ...order, [groupId]: paths }),
    resetGroup: (groupId) => { const next = { ...order }; delete next[groupId]; persist(next); },
  };
}
