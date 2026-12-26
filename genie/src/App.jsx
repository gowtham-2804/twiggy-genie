import { useState, useRef, useEffect, useCallback } from 'react'

const DIETS = ['veg', 'eggetarian', 'nonveg', 'jain']

const PROFILE_PRESETS = [
  { label: 'Vegetarian, peanut allergy', diet: 'veg', allergens: ['peanut'], city: 'Bengaluru', budget: 500 },
  { label: 'Jain, gluten-free', diet: 'jain', allergens: ['gluten'], city: 'Delhi', budget: 800 },
  { label: 'Non-veg, shellfish allergy', diet: 'nonveg', allergens: ['shellfish'], city: 'Chennai', budget: 600 },
]

const SUGGESTED = [
  'order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian',
  'a vegetarian dinner without dairy under 350',
  'jain food, gluten free',
  'something nice',
]

export default function App() {
  const [token, setToken] = useState(null)
  const [user, setUser] = useState(null)
  const [profile, setProfile] = useState(PROFILE_PRESETS[0])
  const [messages, setMessages] = useState([])
  const [input, setInput] = useState('')
  const [cart, setCart] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const scrollRef = useRef(null)

  const scrollToBottom = useCallback(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = scrollRef.current.scrollHeight
  }, [])

  useEffect(() => { scrollToBottom() }, [messages, scrollToBottom])

  const startSession = async (p = profile) => {
    setError('')
    try {
      const res = await fetch('/api/genie/session', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email: null, name: p.name || 'Genie User', password: 'password',
          diet: p.diet, allergens: p.allergens, city: p.city,
          address: '', default_budget: p.budget,
        }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(data?.detail?.message || `Could not start a session (HTTP ${res.status})`)
      setToken(data.token)
      setUser(data.user)
      loadCart(data.token)
      setMessages([{ role: 'assistant', text: "Hi! I'm Twiggy Genie. Tell me what you'd like to order — I'll find it, respect your diet and allergies, and confirm before placing." }])
    } catch (e) {
      setError(e.message || 'Could not start a session — is the backend running?')
    }
  }

  const loadCart = async (tokenOverride) => {
    const authToken = tokenOverride || token
    if (!authToken) return
    const res = await fetch('/api/genie/cart', { headers: { Authorization: `Bearer ${authToken}` } })
    if (res.ok) setCart(await res.json())
  }

  const send = async (text) => {
    const msg = (text || input).trim()
    if (!msg || busy) return
    setInput('')
    setMessages((m) => [...m, { role: 'user', text: msg }])
    setBusy(true)

    const assistantMsg = { role: 'assistant', events: [] }
    setMessages((m) => [...m, assistantMsg])

    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 60000)
    try {
      const res = await fetch('/api/genie/chat', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({ message: msg }),
        signal: controller.signal,
      })
      if (!res.ok) {
        const d = await res.json().catch(() => ({}))
        throw new Error(d?.detail?.message || `Request failed (HTTP ${res.status})`)
      }
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n')
        buffer = lines.pop()
        for (const line of lines) {
          if (!line.startsWith('data: ')) continue
          const payload = line.slice(6)
          if (payload === '[done]') break
          try {
            const ev = JSON.parse(payload)
            assistantMsg.events.push(ev)
            setMessages((m) => [...m])
            if (ev.type === 'cart') setCart(ev.data.cart)
            if (ev.type === 'order') {
              setMessages((m) => [...m, { role: 'system', text: `Order placed: ${ev.data.order.id} — ${ev.data.order.status}` }])
              loadCart()
            }
          } catch { /* ignore partial */ }
        }
      }
      // Flatten text events into a readable transcript.
      assistantMsg.events.forEach((ev) => {
        if (ev.type === 'text') assistantMsg.text = (assistantMsg.text || '') + ev.data.text + '\n'
      })
      assistantMsg.text = assistantMsg.text?.trim()
      setMessages((m) => [...m])
    } catch (e) {
      assistantMsg.text = e.name === 'AbortError'
        ? 'Sorry, that request timed out — please try again.'
        : `Sorry, something went wrong: ${e.message}`
    } finally {
      clearTimeout(timer)
      setBusy(false)
      loadCart()
    }
  }

  // ---- not signed in: profile picker --------------------------------------
  if (!token) {
    return (
      <div className="app">
        <div className="welcome">
          <div className="logo">🍽️ Twiggy Genie</div>
          <p className="tagline">Order food from any AI assistant — safely, every time.</p>
          {error && <p style={{ color: 'crimson' }}>{error}</p>}
          <div className="presets">
            {PROFILE_PRESETS.map((p) => (
              <button key={p.label} className="preset" onClick={() => { setProfile(p); startSession(p) }}>
                {p.label}
              </button>
            ))}
          </div>
          <div className="profile-form">
            <h3>Or set your own profile</h3>
            <div className="row">
              <label>Name<input value={profile.name || ''} onChange={(e) => setProfile({ ...profile, name: e.target.value })} placeholder="Your name" /></label>
              <label>City
                <select value={profile.city} onChange={(e) => setProfile({ ...profile, city: e.target.value })}>
                  {['Bengaluru', 'Mumbai', 'Delhi', 'Hyderabad', 'Chennai', 'Pune'].map((c) => <option key={c}>{c}</option>)}
                </select>
              </label>
            </div>
            <div className="row">
              <label>Diet
                <select value={profile.diet} onChange={(e) => setProfile({ ...profile, diet: e.target.value })}>
                  {DIETS.map((d) => <option key={d} value={d}>{d}</option>)}
                </select>
              </label>
              <label>Default budget (₹)<input type="number" value={profile.budget} onChange={(e) => setProfile({ ...profile, budget: Number(e.target.value) })} /></label>
            </div>
            <label className="allergens">Allergens (comma separated)
              <input value={(profile.allergens || []).join(', ')} onChange={(e) => setProfile({ ...profile, allergens: e.target.value.split(',').map((s) => s.trim()).filter(Boolean) })} />
            </label>
            <button className="primary" onClick={() => startSession()}>Start ordering</button>
          </div>
        </div>
      </div>
    )
  }

  // ---- main chat ----------------------------------------------------------
  return (
    <div className="app">
      <header className="topbar">
        <div className="logo">🍽️ Twiggy Genie</div>
        <div className="user-chip">
          {user?.diet} · {user?.city} · allergens: {(Array.isArray(user?.allergens) ? user.allergens : []).join(', ') || 'none'}
          <button className="switch" onClick={() => { setToken(null); setMessages([]); setCart(null) }}>Switch profile</button>
        </div>
      </header>

      <div className="layout">
        <div className="chat-col">
          <div className="messages" ref={scrollRef}>
            {messages.map((m, i) => (
              <MessageView key={i} msg={m} onAskOption={send} />
            ))}
          </div>
          <div className="suggestions">
            {SUGGESTED.map((s) => (
              <button key={s} className="chip" onClick={() => send(s)} disabled={busy}>{s}</button>
            ))}
          </div>
          <form className="composer" onSubmit={(e) => { e.preventDefault(); send() }}>
            <input
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Ask Genie to order, edit, track or cancel…"
              disabled={busy}
            />
            <button className="primary" type="submit" disabled={busy || !input.trim()}>
              {busy ? '…' : 'Send'}
            </button>
          </form>
        </div>

        <aside className="cart-col">
          <h3>🛒 Your cart</h3>
          {cart && cart.items && cart.items.length > 0 ? (
            <>
              <ul className="cart-items">
                {cart.items.map((it) => (
                  <li key={it.dish_id}>
                    <div className="ci-name">{it.name} <span className="qty">×{it.quantity}</span></div>
                    <div className="ci-meta">₹{it.line_total} · spice {it.spice_level}</div>
                  </li>
                ))}
              </ul>
              <div className="cart-total">Total: ₹{cart.total}</div>
              <div className="cart-eta">Est. delivery: check preview</div>
            </>
          ) : (
            <p className="cart-empty">Your cart is empty. Ask Genie to add something.</p>
          )}
          <div className="profile-card">
            <strong>Your profile</strong>
            <div>Diet: {user?.diet}</div>
            <div>Allergens: {(Array.isArray(user?.allergens) ? user.allergens : []).join(', ') || 'none'}</div>
            <div>Budget: ₹{user?.default_budget}</div>
          </div>
        </aside>
      </div>
    </div>
  )
}

function MessageView({ msg, onAskOption }) {
  if (msg.role === 'user') {
    return <div className="msg user"><div className="bubble">{msg.text}</div></div>
  }
  if (msg.role === 'system') {
    return <div className="msg system"><div className="bubble system-bubble">{msg.text}</div></div>
  }
  return (
    <div className="msg assistant">
      <div className="bubble">
        {msg.text && <div className="text">{msg.text}</div>}
        {msg.events?.filter((e) => e.type === 'tool_result').map((e, i) => (
          <div key={i} className="tool-trace">
            <span className="tool-icon">🔧</span>
            <span className="tool-name">{e.data.name}</span>
            <span className="tool-args">{JSON.stringify(e.data.args)}</span>
            {e.data.result?.ok === false && <span className="tool-err">⚠ {e.data.result.error}</span>}
          </div>
        ))}
        {msg.events?.filter((e) => e.type === 'ask').map((e, i) => (
          <div key={i} className="ask-block">
            <div className="ask-q">{e.data.question}</div>
            <div className="ask-opts">
              {e.data.options.map((o) => (
                <button key={o} className="ask-opt" onClick={() => onAskOption(o)}>{o}</button>
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}
