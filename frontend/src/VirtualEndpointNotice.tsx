export const virtualEndpointCode = 'model_endpoint_virtual_ip'
const historicalHint = '端点解析到虚拟地址，请在高级连接设置开启虚拟地址兼容，或改用真实 DNS 解析后直连或使用本机代理'

export function isVirtualMaterialError(code?: string | null, reason?: string | null) {
  return code ? code === virtualEndpointCode : reason === historicalHint
}

export function VirtualEndpointNotice({ detail, model, locate, insideDetails, bothModels }: {
  detail: string; model: 'vision' | 'text'; locate?: () => void; insideDetails?: boolean; bothModels?: boolean
}) {
  return <div className="virtual-endpoint-notice">
    <div><span>{!locate && !bothModels && (model === 'vision' ? '视觉识图 · ' : '字段整理 · ')}模型地址解析为虚拟 IP</span>
      {locate ? <button type="button" className="text-button" onClick={locate}>前往设置</button>
        : bothModels ? <><a href="#settings?tab=models&virtual_ip=vision">前往视觉识图设置</a>
          <a href="#settings?tab=models&virtual_ip=text">前往字段整理设置</a></>
        : <a href={'#settings?tab=models&virtual_ip=' + model}>前往设置</a>}</div>
    {insideDetails ? <p>{detail}</p> : <details><summary>详细原因</summary><p>{detail}</p></details>}
  </div>
}
