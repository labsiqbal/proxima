import React from 'react'
import { IconChevronRight } from '../shell/icons'
import { afterExitAnimation } from './exitAnimation'

export type DropdownOption = { value: string; label: string; badge?: string; style?: React.CSSProperties }

// App-wide styled dropdown (matches the Wiki picker). Replaces native <select>
// so the open menu is consistently themed, not the OS default.
export function Dropdown({ value, options, onChange, placeholder, className, disabled, minWidth, dropUp, icon, title, ariaLabel }: {
  value: string
  options: DropdownOption[]
  onChange: (value: string) => void
  placeholder?: string
  className?: string
  disabled?: boolean
  minWidth?: number
  dropUp?: boolean
  // Leading glyph inside the trigger, so a dropdown can say what it selects the way
  // the project picker's folder does. Sits in the button, not beside it, to keep the
  // whole control one click target.
  icon?: React.ReactNode
  /** Native tooltip on the trigger (e.g. lock reason while disabled). */
  title?: string
  /** Override the computed accessible name when the default option label is not enough. */
  ariaLabel?: string
}) {
  const [open, setOpen] = React.useState(false)
  const [closing, setClosing] = React.useState(false)
  const ref = React.useRef<HTMLDivElement>(null)
  const menuRef = React.useRef<HTMLDivElement>(null)
  const cancelExitRef = React.useRef<(() => void) | null>(null)
  const menuId = React.useId()

  // Exit before unmount (audit C4): the menu keeps .is-exiting until dd-out
  // ends; aria-expanded flips immediately so the caret swings back on close.
  const close = React.useCallback(() => {
    if (!open || closing) return
    setClosing(true)
    cancelExitRef.current = afterExitAnimation(menuRef.current, () => {
      cancelExitRef.current = null
      setOpen(false)
      setClosing(false)
    })
  }, [closing, open])

  React.useEffect(() => () => cancelExitRef.current?.(), [])

  React.useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => { if (ref.current && !ref.current.contains(e.target as Node)) close() }
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') close() }
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('keydown', onKey)
    return () => { document.removeEventListener('mousedown', onDoc); document.removeEventListener('keydown', onKey) }
  }, [close, open])

  const toggle = () => {
    if (closing) {
      // Re-open mid-exit: cancel the pending unmount and replay the entry.
      cancelExitRef.current?.()
      cancelExitRef.current = null
      setClosing(false)
      return
    }
    if (open) close()
    else setOpen(true)
  }

  const current = options.find(o => o.value === value)
  const triggerLabel = ariaLabel
    ? `${current ? dropdownOptionAriaLabel(current) : (placeholder || 'Select')}. ${ariaLabel}`
    : undefined
  return <div className={`dd ${className || ''}`} ref={ref}>
    <button type="button" className="dd-btn" disabled={disabled} onClick={toggle} style={minWidth ? { minWidth } : undefined} title={title} aria-haspopup="listbox" aria-expanded={open && !closing} aria-controls={menuId} aria-label={triggerLabel}>
      {icon && <span className="dd-icon">{icon}</span>}
      <span className="dd-label">{current ? current.label : (placeholder || 'Select…')}</span>
      {current?.badge && <span className="dd-badge">{current.badge}</span>}
      <span className="dd-caret"><IconChevronRight size={14} /></span>
    </button>
    {open && !disabled && <div className={`dd-menu ${dropUp ? 'up' : ''}${closing ? ' is-exiting' : ''}`} id={menuId} role="listbox" ref={menuRef}>
      {options.map(o => <button type="button" role="option" aria-selected={o.value === value} key={o.value} className={`dd-item ${o.value === value ? 'active' : ''}`} onClick={() => { onChange(o.value); close() }}>
        <span className="dd-label" style={o.style}>{o.label}</span>{o.badge && <span className="dd-badge">{o.badge}</span>}
      </button>)}
    </div>}
  </div>
}

/** Spaced name so label+badge never read as 'Auto-pickDifferent agent'. */
export function dropdownOptionAriaLabel(option: Pick<DropdownOption, 'label' | 'badge'>): string {
  const label = (option.label || '').trim()
  const badge = (option.badge || '').trim()
  return badge ? `${label} ${badge}` : label
}
