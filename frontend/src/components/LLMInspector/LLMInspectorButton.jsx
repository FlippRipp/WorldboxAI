import { useState, useRef, useEffect, useCallback } from 'react';
import { createPortal } from 'react-dom';
import { useLLMInspector } from '../../hooks/useLLMInspector';
import { clampInspectorPosition, parseSavedInspectorPosition } from '../../lib/llmInspectorPos';
import { storage } from '../../lib/storage';

const STORAGE_KEY = 'worldbox_llm_inspector_pos';
const DRAG_THRESHOLD = 4;

function loadPosition() {
  try {
    return parseSavedInspectorPosition(
      storage.getItem(STORAGE_KEY),
      window.innerWidth,
      window.innerHeight,
    );
  } catch {
    return parseSavedInspectorPosition(null, window.innerWidth, window.innerHeight);
  }
}

function savePosition(pos) {
  try { storage.setItem(STORAGE_KEY, JSON.stringify(pos)); } catch { /* ignore storage errors */ }
}

export default function LLMInspectorButton() {
  const { calls, isOpen, showFloatingButton, togglePanel } = useLLMInspector();
  const [position, setPosition] = useState(loadPosition);
  const [dragging, setDragging] = useState(false);
  const dragRef = useRef(null);
  const buttonRef = useRef(null);

  const seen = new Set();
  for (const c of calls) seen.add(c.id);
  const count = seen.size;

  useEffect(() => {
    if (!dragging) return;
    const onMove = (e) => {
      if (!dragRef.current) return;
      const dx = dragRef.current.startX - e.clientX;
      const dy = dragRef.current.startY - e.clientY;
      if (Math.abs(dx) > DRAG_THRESHOLD || Math.abs(dy) > DRAG_THRESHOLD) {
        dragRef.current.moved = true;
        if (dragging === 'pending') setDragging(true);
      }
      if (!dragRef.current.moved) return;
      const rect = buttonRef.current?.getBoundingClientRect();
      setPosition(
        clampInspectorPosition(
          { x: dragRef.current.posX + dx, y: dragRef.current.posY + dy },
          window.innerWidth,
          window.innerHeight,
          rect?.width,
          rect?.height,
        ),
      );
    };
    const onUp = () => {
      const wasTap = dragRef.current && !dragRef.current.moved;
      setDragging(false);
      if (!wasTap) {
        setPosition(p => { savePosition(p); return p; });
      }
      dragRef.current = null;
      if (wasTap) togglePanel();
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
    return () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
    };
  }, [dragging, togglePanel]);

  useEffect(() => {
    const onResize = () => {
      const rect = buttonRef.current?.getBoundingClientRect();
      setPosition(prev => {
        const next = clampInspectorPosition(
          prev,
          window.innerWidth,
          window.innerHeight,
          rect?.width,
          rect?.height,
        );
        return next.x === prev.x && next.y === prev.y ? prev : next;
      });
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  const onPointerDown = useCallback((e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    dragRef.current = {
      startX: e.clientX,
      startY: e.clientY,
      posX: position.x,
      posY: position.y,
      moved: false,
    };
    setDragging('pending');
    e.preventDefault();
  }, [position]);

  if (!showFloatingButton) return null;

  const btn = (
    <button
      ref={buttonRef}
      data-llm-inspector-btn="true"
      onPointerDown={onPointerDown}
      className={`
        fixed z-[9999] select-none touch-none
        flex items-center gap-1.5 px-2.5 py-1.5 rounded-full
        text-xs font-medium shadow-lg
        ${dragging === true ? 'scale-110 cursor-grabbing' : 'cursor-grab'}
        ${isOpen
          ? 'bg-purple-700 text-white ring-2 ring-purple-500/50'
          : 'bg-gray-900/90 text-gray-300 border border-gray-700 hover:bg-gray-800 hover:border-purple-600/50'
        }
      `}
      style={{
        right: `calc(${position.x}px + env(safe-area-inset-right, 0px))`,
        bottom: `calc(${position.y}px + env(safe-area-inset-bottom, 0px))`,
      }}
      title="LLM Call Inspector"
    >
      <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2}
          d="M8 9l3 3-3 3m5 0h3M5 20h14a2 2 0 002-2V6a2 2 0 00-2-2H5a2 2 0 00-2 2v12a2 2 0 002 2z" />
      </svg>
      <span>{count}</span>
    </button>
  );

  return createPortal(btn, document.body);
}
