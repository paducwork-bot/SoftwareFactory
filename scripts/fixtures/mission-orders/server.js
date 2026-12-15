const http = require("node:http")
const { Pool } = require("pg")
const pool = new Pool()
const route = async (req,res) => {
  const send = (code,value) => {res.writeHead(code,{'Content-Type':'application/json'});res.end(JSON.stringify(value))}
  switch(req.method + ' ' + req.url){
    case "POST /orders":
      let text = ''
      for await (const chunk of req) text+=chunk
      const {sku, qty}=JSON.parse(text)
      if(!sku || !Number.isInteger(qty) || qty<1) return send(422,{error:'invalid'})
      return send(201,(await pool.query('INSERT INTO orders(sku,qty) VALUES ($1,$2) RETURNING *',[sku,qty])).rows[0])
    case "GET /orders": return send(200,(await pool.query('SELECT * FROM orders ORDER BY id')).rows)
    default: return send(404,{error:'missing'})
  }
}
pool.query('CREATE TABLE IF NOT EXISTS orders (id serial PRIMARY KEY, sku text, qty integer)').then(()=>{
  http.createServer(route).listen(Number(process.env.PORT), '127.0.0.1')
})
