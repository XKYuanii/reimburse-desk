import { useLayoutEffect, useRef } from 'react'

export function useWorkspaceLayout(enabled: boolean, route: string) {
  const ref = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const workspace = ref.current
    const main = workspace?.querySelector('main')
    if (!enabled || !workspace || !main) return
    const desktop = matchMedia('(min-width:768px)')
    let headers: HTMLElement[] = []
    function measure() {
      if (!desktop.matches) { delete workspace!.dataset.layout; return }
      const style = getComputedStyle(main!)
      const fixedHeight = headers.reduce((sum, node) => sum + node.getBoundingClientRect().height, 0)
      const available = workspace!.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)
        - fixedHeight - headers.length * parseFloat(style.rowGap)
      const threshold = workspace!.dataset.layout === 'flow' ? 400 : 360
      const layout = available < threshold ? 'flow' : 'fit'
      if (workspace!.dataset.layout !== layout) workspace!.dataset.layout = layout
    }
    const sizes = new ResizeObserver(measure)
    function bind() {
      sizes.disconnect()
      headers = []
      for (const node of Array.from(main!.children)) {
        if (node.matches('.workbench,.library,.inbox-panel')) break
        if (node instanceof HTMLElement) { headers.push(node); sizes.observe(node) }
      }
      sizes.observe(workspace!)
      measure()
    }
    const children = new MutationObserver(bind)
    children.observe(main, { childList: true })
    desktop.addEventListener('change', measure)
    bind()
    return () => {
      sizes.disconnect(); children.disconnect()
      desktop.removeEventListener('change', measure)
      delete workspace.dataset.layout
    }
  }, [enabled, route])
  return ref
}
