import fs from 'node:fs/promises'
import path from 'node:path'
import { createRequire } from 'node:module'
import {pathToFileURL} from 'node:url'
import assert from 'node:assert/strict'

const [mode, input, data, target] = process.argv.slice(2)
const json = async file => JSON.parse(await fs.readFile(file, 'utf8'))
const require = createRequire(import.meta.url)
if (mode === 'schema') {
  const base = path.resolve('review-app/node_modules/.pnpm')
  const pkg = (await fs.readdir(base)).find(x=>x.startsWith('ajv@8.'))
  assert(pkg, 'review-app 缺少 Ajv 8，不能略过线上格式预检')
  const Ajv = require(path.join(base,pkg,'node_modules/ajv'))
  const schema = await json(input)
  const qs = schema?.anyOf?.[1]?.properties?.exercise?.properties?.item_list?.items?.anyOf?.[1]
  if (qs?.properties?.type_code?.const === 'question_stem' && !qs.properties.parent_key) {
    qs.properties.parent_key = { type: 'string', pattern: '\\S' }
    console.warn('[schema] tools/list 未声明 question_stem.parent_key，已按用户确认放行三级嵌套预检（实际以后端返回为准）')
  }
  const validate = new Ajv({strict:false}).compile(schema)
  const errors = []
  for (const [i, row] of (await json(data)).list.entries()) {
    if (!validate(row)) errors.push({index:i, issue:validate.errors[0]})
  }
  if (errors.length) throw Error(JSON.stringify(errors.slice(0,12))+' 共 '+errors.length+' 题格式不符')
  console.log('线上导入格式预检通过')
} else {
  const modules = process.env.WEIXUE_NODE_MODULES || path.resolve(path.dirname(process.execPath),'../node_modules')
  const tool = require.resolve('@oai/artifact-tool',{paths:[modules]})
  const {SpreadsheetFile,FileBlob} = await import(pathToFileURL(tool))
  const open = async file => SpreadsheetFile.importXlsx(await FileBlob.load(file))
  const wb = await open(input)
  const sheets = ['上线台账','模块核验','题目映射'].map(name=>wb.worksheets.getItem(name))
  const [log,mod,map] = sheets
  const titles = [
    ['上线日期','书号','教材','版本','学科','章节版本 ID','本地题数','线上题数','已回写','状态'],
    ['模块','本地题数','单选题','简答题','结构题','线上题数','已回写'],
    ['本地 ID','线上 ID','题型','模块','小节','题号','线上章节 ID','导入任务 ID']
  ]
  const line = (s,r,n) => s.getRangeByIndexes(r-1,1,1,n)
  const last = s => s.getUsedRange(true).getLastRow().rowIndex+1
  sheets.forEach((s,i)=>assert.deepEqual(line(s,3,titles[i].length).values[0],titles[i],'台账列已变更'))
  assert.equal(log.getRange('C4').values[0][0],'5A_TR','原始台账记录缺失')
  if(mode==='inspect') console.log('台账结构通过',sheets.map(last))
  else {
    assert.equal(mode,'update')
    const r=await json(data)
    const n=r.detail.length
    const labels={single_choice:'单选题',multiple_choice:'多选题',short_answer:'简答题',structured:'结构题'}
    const detail=r.detail.map(([key,id,type,...rest])=>{
      assert(labels[type],type)
      return [key,id,labels[type],...rest,r.book,r.cv]
    })
    const summary=[r.date,r.book,r.title,'结构转换版','必修数学',r.cv,n,n,n,'已上线并回写',r.build,r.package]
    const entries=log.getRange('B4:M'+last(log)).values
    const existing=entries.filter(row=>row[1]===r.book && row[5]===r.cv)
    const original=r.book==='5A_TR'&&r.cv===409
    const old=map.getRange('B4:K'+last(map)).values
    if(existing.length){
      assert.equal(existing.length,1,'重复台账记录')
      const saved=existing[0]
      assert.deepEqual(saved.slice(6,10),summary.slice(6,10))
      if(original){
        assert.equal(log.getRange('D9').values[0][0],r.build)
        assert.equal(log.getRange('D13').values[0][0],r.package)
      } else assert.deepEqual(saved.slice(10),summary.slice(10))
      const rows=old.filter(x=>original?!x[8]:x[8]===r.book&&x[9]===r.cv)
      assert.deepEqual(rows.map(x=>x.slice(0,8)),detail.map(x=>x.slice(0,8)),'历史 ID 明细不一致')
      console.log('同一构建已登记，保持原文件不变')
    } else {
      assert(!entries.some(x=>x[5]===r.cv),'章节版本已属于其他书号')
      const used=new Set(old.map(x=>String(x[1])))
      assert(!detail.some(x=>used.has(String(x[1]))),'线上 ID 与历史台账重复')
      const header = (s,row,values)=>{
        const h=line(s,row,values.length)
        h.values=[values]
        h.format={fill:'#166D73',font:{bold:true,color:'#FFFFFF'},rowHeight:25}
      }
      const write=(s,row,values)=>{
        const range=s.getRangeByIndexes(row-1,1,values.length,values[0].length)
        range.values=values
        range.format={font:{color:'#1A3F55',size:10},rowHeight:22}
      }
      // The first release has a merged notes block below row 4. Append below it.
      if(last(log)===16)header(log,18,[...titles[0],'构建标识','导入包 SHA-256'])
      assert.deepEqual(line(log,18,12).values[0],[...titles[0],'构建标识','导入包 SHA-256'])
      const pos=last(log)+1
      write(log,pos,[summary])
      log.getRange('K'+pos).format.fill='#C9F0DE'
      log.getRange('L18:M18').format.columnWidth=67
      const counts=new Map()
      for(const x of detail){
        const vals=counts.get(x[3])||[x[3],0,0,0,0,0,0]
        vals[1]++; vals[5]++; vals[6]++
        const col={'单选题':2,'简答题':3,'结构题':4,'多选题':7}[x[2]]
        vals[col]=(vals[col]||0)+1
        counts.set(x[3],vals)
      }
      const start=last(mod)+3, end=start+counts.size
      header(mod,start-1,[...titles[1],'多选题','书号','章节版本 ID'])
      write(mod,start,[...counts.values()].map(x=>[...x.slice(0,7),x[7]||0,r.book,r.cv]))
      mod.getRange('I3:K3').format.columnWidth=18
      mod.getRange('B'+end).values=[['合计']]
      mod.getRange('C'+end+':I'+end).formulas=[Array.from('CDEFGHI',c=>'=SUM('+c+start+':'+c+(end-1)+')')]
      mod.getRange('B'+end+':K'+end).format={fill:'#D1EAE5',font:{bold:true,color:'#124942'},rowHeight:26}
      if(!map.getRange('J3').values[0][0]){
        map.getRange('J3:K3').values=[['书号','章节版本 ID']]
        map.getRange('J3:K3').format={fill:'#166D73',font:{bold:true,color:'#FFFFFF'},columnWidth:18}
      }
      const first=last(map)+1
      write(map,first,detail)
      const out=await SpreadsheetFile.exportXlsx(wb)
      await out.save(target)
      const saved=await open(target)
      assert.deepEqual(line(saved.worksheets.getItem('上线台账'),pos,12).values[0],summary)
      const all=saved.worksheets.getItem('题目映射').getRange('B4:K'+(first+n-1)).values
      assert.deepEqual(all.slice(0,old.length),old,'历史数据发生变化')
      assert.deepEqual(all.slice(old.length),detail,'明细保存后不一致')
      assert.equal(saved.worksheets.getItem('模块核验').getRange('C'+end).values[0][0],n)
    }
  }
}
