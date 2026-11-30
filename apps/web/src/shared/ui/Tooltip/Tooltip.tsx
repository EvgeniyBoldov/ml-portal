import React, {
  useState,
  useRef,
  useEffect,
  useLayoutEffect,
  useCallback,
} from 'react';
import { createPortal } from 'react-dom';
import styles from './Tooltip.module.css';

type TooltipPosition = 'top' | 'bottom' | 'left' | 'right';

interface TriggerRect {
  top: number;
  left: number;
  width: number;
  height: number;
}

interface TooltipCoords {
  top: number;
  left: number;
  position: TooltipPosition;
  /** Offset (px) of the arrow along the tooltip edge that faces the trigger */
  arrow: number;
}

interface TooltipProps {
  content: React.ReactNode;
  children: React.ReactNode;
  /** Preferred position, auto-flips if no space */
  position?: TooltipPosition;
  delay?: number;
  className?: string;
  /** Max width of tooltip in px */
  maxWidth?: number;
}

const GAP = 8;
/** Minimal distance from the viewport edges */
const EDGE = 8;
/** Minimal distance of the arrow from the tooltip corners */
const ARROW_MIN = 12;
const TOOLTIP_W = 280;

const OPPOSITE: Record<TooltipPosition, TooltipPosition> = {
  top: 'bottom',
  bottom: 'top',
  left: 'right',
  right: 'left',
};

function place(
  trigger: TriggerRect,
  pos: TooltipPosition,
  tooltipW: number,
  tooltipH: number
): { top: number; left: number } {
  const cx = trigger.left + trigger.width / 2;
  const cy = trigger.top + trigger.height / 2;

  if (pos === 'top')
    return { top: trigger.top - tooltipH - GAP, left: cx - tooltipW / 2 };
  if (pos === 'bottom')
    return { top: trigger.top + trigger.height + GAP, left: cx - tooltipW / 2 };
  if (pos === 'left')
    return { top: cy - tooltipH / 2, left: trigger.left - tooltipW - GAP };
  return { top: cy - tooltipH / 2, left: trigger.left + trigger.width + GAP };
}

/**
 * Positions the tooltip by its *real* (measured) size: text may wrap to several lines,
 * so the box height is known only after rendering. Flips to the side that fits the viewport.
 */
function calcPosition(
  trigger: TriggerRect,
  preferred: TooltipPosition,
  tooltipW: number,
  tooltipH: number
): TooltipCoords {
  const vw = window.innerWidth;
  const vh = window.innerHeight;

  const fits = ({ top, left }: { top: number; left: number }) =>
    top >= EDGE &&
    top + tooltipH <= vh - EDGE &&
    left >= EDGE &&
    left + tooltipW <= vw - EDGE;

  const candidates: TooltipPosition[] = [
    preferred,
    OPPOSITE[preferred],
    'top',
    'bottom',
    'left',
    'right',
  ];
  const position =
    candidates.find(pos => fits(place(trigger, pos, tooltipW, tooltipH))) ??
    preferred;
  const provisional = place(trigger, position, tooltipW, tooltipH);

  // Keep inside the viewport even when no side fits entirely (e.g. small screens)
  const top = Math.max(EDGE, Math.min(provisional.top, vh - tooltipH - EDGE));
  const left = Math.max(EDGE, Math.min(provisional.left, vw - tooltipW - EDGE));

  // The arrow points at the trigger centre and stays away from the tooltip corners
  const vertical = position === 'top' || position === 'bottom';
  const arrow = vertical
    ? Math.max(
        ARROW_MIN,
        Math.min(trigger.left + trigger.width / 2 - left, tooltipW - ARROW_MIN)
      )
    : Math.max(
        ARROW_MIN,
        Math.min(trigger.top + trigger.height / 2 - top, tooltipH - ARROW_MIN)
      );

  return { top, left, position, arrow };
}

export function Tooltip({
  content,
  children,
  position = 'top',
  delay = 150,
  className = '',
  maxWidth = TOOLTIP_W,
}: TooltipProps) {
  /** Trigger rect while the tooltip is open (null = hidden) */
  const [trigger, setTrigger] = useState<TriggerRect | null>(null);
  /** Final placement; null until the rendered tooltip has been measured */
  const [coords, setCoords] = useState<TooltipCoords | null>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const triggerRef = useRef<HTMLDivElement>(null);
  const tooltipRef = useRef<HTMLDivElement>(null);

  const showTooltip = useCallback(() => {
    timeoutRef.current = setTimeout(() => {
      const element = triggerRef.current;
      if (element) {
        const { top, left, width, height } = element.getBoundingClientRect();
        setTrigger({ top, left, width, height });
      }
    }, delay);
  }, [delay]);

  const hideTooltip = useCallback(() => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    setTrigger(null);
    setCoords(null);
  }, []);

  // The tooltip is first rendered hidden, measured (wrapping defines its real size),
  // then placed and shown — all before the browser paints, so it never flickers.
  useLayoutEffect(() => {
    const element = tooltipRef.current;
    if (!trigger || !element) return;
    const { width, height } = element.getBoundingClientRect();
    setCoords(calcPosition(trigger, position, width, height));
  }, [trigger, position, content]);

  useEffect(() => {
    const handleScroll = () => {
      hideTooltip();
    };

    window.addEventListener('scroll', handleScroll, true);
    window.addEventListener('resize', hideTooltip);

    return () => {
      if (timeoutRef.current) clearTimeout(timeoutRef.current);
      window.removeEventListener('scroll', handleScroll, true);
      window.removeEventListener('resize', hideTooltip);
    };
  }, [hideTooltip]);

  const open = trigger !== null;
  const shownPosition = coords?.position ?? position;
  const horizontal = shownPosition === 'top' || shownPosition === 'bottom';
  // Never wider than the viewport
  const maxW = Math.max(
    EDGE * 2,
    Math.min(maxWidth, window.innerWidth - EDGE * 2)
  );

  return (
    <div
      ref={triggerRef}
      className={[styles.wrapper, className].join(' ')}
      onMouseEnter={showTooltip}
      onMouseLeave={hideTooltip}
      onFocus={showTooltip}
      onBlur={hideTooltip}
    >
      {children}
      {open &&
        content &&
        createPortal(
          <div
            ref={tooltipRef}
            className={[styles.tooltip, styles[shownPosition]].join(' ')}
            style={{
              top: coords?.top ?? 0,
              left: coords?.left ?? 0,
              maxWidth: maxW,
              visibility: coords ? 'visible' : 'hidden',
            }}
            role="tooltip"
          >
            {content}
            <div
              className={styles.arrow}
              style={
                coords
                  ? horizontal
                    ? { left: coords.arrow }
                    : { top: coords.arrow }
                  : undefined
              }
            />
          </div>,
          document.body
        )}
    </div>
  );
}
